# Data sources and contracts

cost-committee reads files only. The user drops exports into one folder; nothing holds credentials or calls a live API. Every input goes through `scripts/ledger.py`, which seats never run themselves.

## Inputs

| Input | Format | Needed for |
|---|---|---|
| Cloud bill | AWS CUR 2.0 CSV, read natively | compute, data-and-storage, code-efficiency |
| Every other paid provider | The usage CSV below | metered-apis |
| Seat list | CSV, names hashed at load | saas-seats (the lens runs only when this is supplied) |
| Performance evidence (optional) | APM, trace or query-log export, reduced to operation, count, duration and route template; queries become fingerprints | Turns a code-efficiency share from *estimated* into *allocated* |
| Traffic | Request counts for the period | Cost per request or per user |

Recon never opens `.env`, `*.tfstate`, `*.tfvars`, `.npmrc`, `.pypirc` or registry credentials.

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

Mapping a provider's own export into this format is a documented, tested column mapping, added per provider with headers taken from a real export. Adding a provider never changes the claim schema.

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

- **Tables:** `cost_lines`, `usage`, `perf`, `traffic`, `seats`. `ledger.py` checks column names against the table.
- **Measures:** `count`, or `sum`, `avg`, `min` and `max` over a column.
- **Filters:** up to 8, with `=`, `!=`, `<`, `<=`, `>`, `>=`, `in` (a list) and `prefix` (a string).
- **Shape:** up to 3 `group_by` columns, `order` by value, `limit` up to 1000 rows.

## Claims (`schemas/claim.schema.json`, version 1)

A claim says what to compute, never the result. It has no money fields: `ledger.py` fills in current cost, `saving_now` and `saving_deferred`.

- **Anchors:** one or more billed `line_items` and the cited `queries`. A code-efficiency claim adds `code_locations` (`file:line`, repo-relative).
- **`billing_model`** decides how a saving can arise:
  - `metered` uses `metered_reduction`: units removed (from a query) or a stated fraction, priced at the marginal rate.
  - `provisioned` uses `step_down`: a smaller `target_sku`, only with a cited `headroom_query`. Otherwise the method is `none`, meaning "performance only, $0".
  - `per_seat` uses `seat_removal`, with a `seats_query`.
  - metered-apis claims are always `metered`, and saas-seats claims are always `per_seat`.
- **Evidence class:**
  - `allocated` needs an `allocation` with `share_source: measured` (a driver query over performance evidence).
  - Any assumed number (an assumed share or reduction fraction) makes the claim `estimated` and requires a written `assumption`.
- **`commitment`** (reserved instance, prepaid credit, minimum spend, annual term): below it the saving is $0 now and deferred to `renewal_date`.
