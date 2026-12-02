# Data sources and contracts

cost-committee reads files only. The user drops exports into one folder; nothing holds credentials or calls a live API. Every input goes through `scripts/ledger.py`, which seats never run themselves.

## Inputs

| Input | Format | Needed for |
|---|---|---|
| Cloud bill | AWS CUR 2.0 CSV, read natively | compute, data-and-storage, code-efficiency |
| Every other paid provider | The usage CSV below | metered-apis |
| Seat list | CSV; names and phone numbers dropped, the user (email or ID) hashed at load | saas-seats (the lens runs only when this is supplied) |
| Performance evidence (optional) | APM, trace or query-log export, reduced to operation, count, duration and route template; queries become fingerprints | Turns a code-efficiency share from *estimated* into *allocated* |
| Traffic | Request counts for the period | Cost per request or per user |
| Utilisation | CPU, memory or connections p95 and max per instance or database (CloudWatch or similar) | Headroom for a step-down and proof that a resource is idle (compute, data-and-storage, code-efficiency) |

Recon never opens `.env`, `*.tfstate`, `*.tfvars`, `.npmrc`, `.pypirc` or registry credentials.

## Loading (`ledger.py load`)

The user puts every export in one folder. A file's kind comes from the first part of its path that starts with `cur`, `usage`, `estimate`, `seats`, `perf`, `traffic` or `utilisation` (a folder name or a file-name prefix such as `usage-twilio.csv`). Files are `.csv` or `.csv.gz`; anything else is listed as ignored, and hidden files and folders are never read. Each file has a row cap and a byte cap (`--max-rows`, `--max-bytes`); exceeding one, or a rejected header, fails the load and rolls it back. Rows outside the period are *skipped*, malformed rows *rejected*, and both are counted per file with a reason.

Each loader keeps only these columns; everything else in the file is dropped, including billing tags.

| Kind | Columns read | Stored as |
|---|---|---|
| `cur` | `bill_billing_period_start_date`, `line_item_line_item_type`, `line_item_product_code`, `line_item_usage_type`, `line_item_resource_id`, `line_item_usage_account_id`, `line_item_usage_amount`, `line_item_unblended_rate`, `line_item_unblended_cost`, `line_item_currency_code`, `pricing_unit`, `product_instance_type`, `reservation_effective_cost`, `reservation_unused_amortized_upfront_fee_for_billing_period`, `reservation_unused_recurring_fee`, `reservation_reservation_a_r_n` | `cost_lines`; account ID hashed, resource reduced to its last ARN segment |
| `usage` | exactly the eight usage-CSV columns | `usage` and `cost_lines` |
| `estimate` | exactly the eight usage-CSV columns, as written by `ledger.py estimate` | `usage` and `cost_lines`, with `source` = `estimate`; every figure from it is *estimated* (see *Estimate mode*) |
| `seats` | `product`, `plan`, `last_active` (YYYY-MM-DD, blank = never), `price`, `currency`, and `email` or `user_id` (hashed) | `seats` and one `cost_lines` row per seat |
| `perf` | `operation`, `count`, `duration_ms` (mean per call), `route`, `statement` | `perf`; route becomes a template, statement a fingerprint |
| `traffic` | `route`, `requests`, optional `period` | `traffic`; route becomes a template |
| `utilisation` | `resource`, `metric` (`cpu`, `memory` or `connections`), `p95` and `max` (percent, 0–100, p95 ≤ max), optional `period` | `utilisation`; resource reduced to its last ARN segment, as in CUR line IDs |

**Money basis.** `cost` is amortised and pre-tax in the bill currency. CUR line types become charge types: `Usage` → `usage` (unblended cost), `DiscountedUsage` → `reserved` (`reservation_effective_cost`), `RIFee` → `ri_fee` (unused amortised upfront plus unused recurring fee), `Tax` → `tax`, `Credit` → `credit`, `Refund` → `refund`, `Fee` → `fee`, discounts → `discount`. RI upfront fees are skipped because they are already amortised into the lines above; Savings Plan lines are skipped (out of v0.1). Usage-CSV rows with negative cost are `credit`. The load prints one subtotal per currency (`pre_tax`, `tax`, `by_charge_type`); currencies are never added.

**Scrubbing.** Account IDs and seat users are salted SHA-256 hashes (16 hex characters, consistent within one load). Names, phone numbers and card data are never read. Emails and long digit runs left in free text (operation, plan, product, route) are replaced by `[email]` and `[number]`. Route templates drop the query string and replace numeric, hex or UUID-like and email segments with `:id` (`/orders/123?ref=…` → `/orders/:id`). SQL fingerprints drop comments and replace string, numeric and hex literals with `?`, collapsing `IN (?, ?, …)` to `IN (?)`.

**Seats billed twice.** When a seat product also appears as a `provider` or `sku` in a usage CSV for the period, `load` adds a warning naming the seat line and the usage line; its cost is then in the bill twice. The load still succeeds: remove one of the two sources and load again.

**Seats.** `days_inactive` counts from `last_active` to the first day after the period. A seat never used has `never_active = 1` and `days_inactive = 99999`, so a `days_inactive >= 90` query includes it.

## Line IDs

Claims cite billed lines by the IDs `load` assigns. Characters outside `A-Z a-z 0-9 : _ . -` become `-`; an ID over 128 characters is cut and ends in a 16-character hash.

| Source | Line ID | Example |
|---|---|---|
| CUR | `cur:<product_code>:<usage_type>[/<resource>]`, with the charge type in place of an empty usage type; `<resource>` is the last `:` or `/` segment of the resource ID | `cur:AmazonRDS:USE1-InstanceUsage:db.r6g.xlarge/orders-primary` |
| Usage CSV | `usage:<provider>:<period>:<sku>` | `usage:twilio:2026-11:sms-outbound-us` |
| Estimate | `estimate:<provider>:<period>:<sku>` | `estimate:twilio:2026-11:sms-outbound-us` |
| Seat list | `seats:<product>:<period>` | `seats:design-tool:2026-11` |

Rows sharing an ID form one line: a resource's credits net against its usage, and tiered rows of one SKU add up. A line's **cost** is the sum of its non-tax rows; its **quantity** and **SKU** come from its usage rows (`product_instance_type` when present, else the usage type); its **marginal rate** is the lowest non-zero usage rate, the last tier reached under volume pricing.

## Tables

| Table | Columns |
|---|---|
| `cost_lines` | `line_id`, `source`, `provider`, `product`, `usage_type`, `sku`, `resource`, `account`, `period`, `charge_type`, `unit`, `quantity`, `rate`, `cost`, `currency` |
| `usage` | `line_id`, `provider`, `period`, `sku`, `unit`, `quantity`, `rate`, `cost`, `currency` |
| `perf` | `operation`, `route`, `fingerprint`, `count`, `duration_ms` |
| `traffic` | `route`, `period`, `requests` |
| `utilisation` | `resource`, `metric`, `period`, `p95`, `max` |
| `seats` | `line_id`, `product`, `plan`, `user`, `last_active`, `period`, `days_inactive`, `never_active`, `price`, `currency` |

## Usage CSV (`schemas/usage-csv.schema.json`, version 1)

Exactly these eight columns, in any order. An unknown or missing column rejects the whole file and names the column.

| Column | Meaning |
|---|---|
| `provider` | Lower-case slug, such as `twilio`, `anthropic`, `stripe` |
| `period` | Billing month, `YYYY-MM` |
| `sku` | The provider's billed item, such as `sms-outbound-us` or `claude-sonnet-input` |
| `unit` | What `quantity` counts: `message`, `request`, `mtok`, `transaction` |
| `quantity` | Units billed, never negative |
| `rate` | Price per unit actually charged; for tiered pricing, the marginal tier's rate |
| `cost` | Amortised pre-tax amount; credits and refunds are negative |
| `currency` | ISO 4217 code. Each currency is subtotalled separately and never added to another |

Mapping a provider's own export into this format is a documented, tested column mapping (see *Provider mappings*). Adding a provider never changes the claim schema.

## Provider mappings

`scripts/map_usage.py` turns a provider's own export into a usage CSV. Only the Comptroller runs it, before `load`:

```text
map_usage.py {anthropic,openai,stripe,twilio} INPUT > EXPORTS/usage-<provider>.csv
```

Rows are summed per period, SKU, unit and currency. `rate` is cost ÷ quantity, an average; for a tiered SKU, replace it with the marginal tier rate before loading. A line with no unit count gets `unit` = `cost`, `quantity` = its cost and `rate` = 1, so a stated reduction fraction still prices correctly; a units-removed query cannot be used on it. Every field named below appears in the provider's public API reference (checked 2026-12-02). No provider documents the columns of its dashboard CSV download, so those files are not supported: export through the API instead. `tests/test_mappings.py` runs each mapping on a sample and loads the result.

| Provider | Input | `period` | `sku` | `unit` / `quantity` | `cost` | `currency` |
|---|---|---|---|---|---|---|
| `anthropic` | Admin API cost report (`GET /v1/organizations/cost_report`) JSON: `data[]` buckets with `starting_at` and `results[]` | month of `starting_at` | `model`-`token_type`, else `cost_type`, else `description`; `-batch` when `service_tier` is `batch` | `cost` / cost (the report has no token counts) | `amount` ÷ 100 (documented as cents in a decimal string) | `currency` |
| `openai` | Costs API (`GET /v1/organization/costs`) JSON: `data[]` buckets with `start_time` (Unix seconds) and `results[]` | month of `start_time`, UTC | `line_item` | `quantity_unit` / `quantity`; `cost` / cost when either is null | `amount.value` | `amount.currency`, upper-cased |
| `stripe` | Itemized balance change report CSV (`balance_change_from_activity.itemized`) | month of `created_utc` | `<reporting_category>-fee` | `transaction` / one per row with a non-zero `fee` | `fee` (documented in major units) | `currency`, upper-cased |
| `twilio` | Usage Records API (`Usage/Records.json`) JSON: `usage_records[]`, or a bare array | month of `start_date`; a record whose `end_date` is in another month is refused | `category` | `count_unit` / `count` | `price` (number or numeric string) | `price_unit`, upper-cased |

What is not verified, and how the mapping handles it:

- **OpenAI `amount.value`:** the reference does not say whether it is dollars or cents. The mapping takes major units. Check the mapped total against the invoice before trusting it.
- **Anthropic quantities:** the cost report has no token counts. Token counts are in the separate usage report, whose fields this mapping does not read. Anthropic's newer Usage and Cost Analytics API was not checked.
- **Stripe columns:** the column list was verified for `balance_change_from_activity.itemized.6`; earlier versions are assumed to carry the same `created_utc`, `currency`, `fee` and `reporting_category` columns. Standalone fee rows (`reporting_category` = `fee`) are left out with a warning, because the column and sign that carry their amount are not documented; add them by hand.
- **Twilio rollups and list key:** whether some categories are totals of others was not checked. If an export holds both a total and its parts, keep only the parts, or the cost is counted twice. The `usage_records` key of the list response was not confirmed in the reference; a bare array is also accepted.

## Queries (`schemas/query.schema.json`, version 1)

A seat asks for a number by writing one JSON file under `queries/` and citing its path. There is no SQL and no free text.

```json
{
  "schema_version": "query/1",
  "table": "cost_lines",
  "measure": { "fn": "sum", "column": "cost" },
  "where": [{ "column": "line_id", "op": "=", "value": "cur:db-instance:orders-primary" }]
}
```

- **Tables:** `cost_lines`, `usage`, `perf`, `traffic`, `seats`, `utilisation`. `ledger.py` checks column names against the table.
- **Measures:** `count`, or `sum`, `avg`, `min` and `max` over a column.
- **Filters:** up to 8, with `=`, `!=`, `<`, `<=`, `>`, `>=`, `in` (a list) and `prefix` (a string).
- **Shape:** up to 3 `group_by` columns, `order` by value, `limit` up to 1000 rows.
- **Currency:** a `sum`, `avg`, `min` or `max` of a money column (`cost`, `rate`, `price`) that spans currencies is refused; filter `currency` or group by it. A one-currency result names its currency.
- **Result:** `{"value": …}` with no `group_by`, otherwise `{"rows": [...]}`. Claim inputs (driver, denominator, units, seats, headroom) must be one number.

## Claims (`schemas/claim.schema.json`, version 1)

A claim says what to compute, never the result. It has no money fields: `ledger.py` fills in current cost, `saving_now` and `saving_deferred`.

- **Anchors:** one or more billed `line_items` and the cited `queries`. A code-efficiency claim adds `code_locations` (`file:line`, repo-relative).
- **`billing_model`** decides how a saving can arise:
  - `metered` uses `metered_reduction`: units removed (from a query) or a stated fraction, priced at the marginal rate.
  - `provisioned` uses `step_down`: a smaller `target_sku`, only with a cited `headroom_query` that reads the resource's `utilisation`. Otherwise the method is `none`, meaning "performance only, $0".
  - `per_seat` uses `seat_removal`, with a `seats_query`.
  - metered-apis claims are always `metered`, and saas-seats claims are always `per_seat`.
- **Evidence class:**
  - `allocated` needs an `allocation` with `share_source: measured` (a driver query over performance evidence).
  - Any assumed number (an assumed share or reduction fraction) makes the claim `estimated` and requires a written `assumption`.
- **`commitment`** (reserved instance, prepaid credit, minimum spend, annual term): below it the saving is $0 now and deferred to `renewal_date`.

## How `ledger.py` prices a claim

Every query a claim references must also be listed in `queries`, and every listed query must run.

- **Share.** No `allocation`: the whole line (1). `assumed`: `assumed_share`. `measured`: driver ÷ denominator, where both queries read the same column of the same table, that table is `perf` or `traffic`, and the result is between 0 and 1. A measured share makes the claim *allocated*; any assumed number, or any cited line from an `estimate` file, makes it *estimated*.
- **metered** (`metered_reduction`): units removed × the line's marginal rate. Units come from `units_removed_query` (one line item only) or `reduction_fraction` × share × the line's quantity.
- **provisioned** (`step_down`): line cost × (1 − target price ÷ current price), both from the pricing snapshot, so the billed rate and its discounts carry through. It needs a headroom query that returns a number; otherwise, and for `none`, the saving is "performance only", 0.
- **per_seat** (`seat_removal`): seats from `seats_query` × the line's cost per seat.
- **Caps and checks.** Each line's saving is capped at that line's cost. Across all claims in one run, a claim without an allocation counts as 100% of each line it cites. When a line's shares add up to more than 100%, the claim with the largest saving (now plus deferred; ties by id, ascending) stays and the others are rejected: "overlaps <id> on <line>".
- **Commitments.** `saving_now` is 0 and the saving moves to `saving_deferred`, from `renewal_date`.
- **Totals.** Per currency, *verified* (measured, derived, allocated) and *estimated* savings, now and deferred, never added together.

## Estimate mode (`schemas/estimate.schema.json`, version 1)

With no bill, the Comptroller states what the app would use and lets the script price it. It writes one `estimate/1` file and never types a price or cost:

```json
{
  "schema_version": "estimate/1",
  "period": "2026-11",
  "items": [
    { "provider": "twilio", "sku": "sms-outbound-us", "unit": "segment",
      "quantity": { "low": 40000, "high": 160000 },
      "assumption": "2 OTP texts per sign-in, 20,000 to 80,000 sign-ins a month, as the user stated" }
  ],
  "traffic": [
    { "route": "/orders/:id", "requests": { "low": 500000, "high": 2000000 },
      "assumption": "the user's stated range of order page views a month" }
  ]
}
```

`ledger.py estimate` checks it (low ≤ high, each provider and SKU once), prices every item from the snapshot (`rate` = snapshot price, `cost` = quantity × rate, `currency` from the snapshot) and writes `<out>/low/` and `<out>/high/`, each with `estimate-usage.csv` (usage-csv/1 columns) and, when traffic is stated, `traffic.csv`. A SKU missing from the snapshot, or stated in a different unit from the snapshot's, refuses the whole estimate and is named. Load each folder into its own db and run the usual pipeline against both; the report shows low to high.

Every line from an `estimate` file is labelled, so no figure from it can pass as measured:

- `cost_lines.source` is `estimate` and its line IDs start `estimate:`.
- `load` totals add `estimated_pre_tax` per currency, the part of `pre_tax` that came from estimate files. A load with no estimate file has no such key.
- A claim citing an estimate line is *estimated*, whatever it declares; `verify` marks a claim that declared otherwise *corrected*, and its saving counts in the estimated total.
- `verify`'s reconciliation adds `estimated_billed` per currency.

## Pricing snapshot (`pricing/1`)

Only the Comptroller fetches prices, from the fixed URLs in `pricing-sources.md`, into one JSON file passed with `--pricing`. Every SKU carries its own date and source.

```json
{
  "schema_version": "pricing/1",
  "prices": {
    "db.r6g.xlarge": { "price": 0.45, "unit": "hour", "currency": "USD", "date": "2026-12-01", "source": "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonRDS/current/us-east-1/index.csv" },
    "db.r6g.large":  { "price": 0.225, "unit": "hour", "currency": "USD", "date": "2026-12-01", "source": "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonRDS/current/us-east-1/index.csv" }
  }
}
```

`price` is positive, `currency` an ISO 4217 code, `date` YYYY-MM-DD, `source` an `https://` URL. A step-down needs the line's current SKU and the target in the line's currency and the same unit, with the target cheaper.

## Attribution map (`attribution/1`)

Reconciliation compares billed pre-tax cost with the cost attributed to components. The Comptroller writes the map from recon; an entry is an exact line ID or a prefix ending in `*`, and a line belongs to the first component that matches.

```json
{
  "schema_version": "attribution/1",
  "components": {
    "orders-api": ["cur:AmazonRDS:*", "usage:maps:*"],
    "messaging": ["usage:twilio:2026-11:sms-outbound-us"]
  }
}
```

Without a map, `verify` attributes the line items of the claims it did not reject.

## CLI

Every command prints one JSON document on stdout and exits 1 on an error (`{"error": "..."}`) or a failed load. `query`, `allocate` and `verify` open the db read-only.

```text
ledger.py load EXPORTS --db LEDGER.db [--period YYYY-MM] [--max-rows N] [--max-bytes N]
ledger.py query QUERY.json --db LEDGER.db
ledger.py allocate CLAIM.json... --db LEDGER.db [--workspace DIR] [--pricing SNAPSHOT.json]
ledger.py verify CLAIM.json... --db LEDGER.db [--workspace DIR] [--pricing SNAPSHOT.json]
                 [--reported ALLOCATE.json] [--attribution MAP.json] [--gap-pct 5] [--gap-abs 1000]
ledger.py estimate ASSUMPTIONS.json --pricing SNAPSHOT.json --out DIR
```

- `--period` defaults to the last full calendar month; caps default to 2,000,000 rows and 1 GiB per file.
- `--workspace` is the folder holding `queries/` (default: the current directory).
- `allocate` prints, per claim, `status`, `evidence_class`, `currency`, `current_cost`, `share`, `attributed_cost`, `saving_now`, `saving_deferred`, `deferred_from`, `note` and the `inputs` used (query results, line figures, units, seats, snapshot prices, capped lines), then `totals`.
- `verify` adds a `verdict` per claim: *rejected* (with the reason), *corrected* (the declared evidence class, or a figure in `--reported`, differs from the recomputed one; the recomputed figures stand) or *accepted*. Rejected claims are listed and left out of `totals`. `reconciliation` gives, per currency, `billed`, `attributed`, `gap`, `threshold` = min(`--gap-pct` of the bill, `--gap-abs`), `flagged`, `by_component` and the ten largest unattributed lines. The gap is always printed.
- `estimate` prints `evidence_class` (`estimated`), `period`, per level its `folder`, `files` and `totals` per currency, every stated `assumption`, and the snapshot `pricing` it used.
