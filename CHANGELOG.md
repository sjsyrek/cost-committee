# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- **Versioned schemas** in `schemas/` (JSON Schema 2020-12), the contract between seats and `ledger.py`:
  - `claim/1`: what a seat submits. It carries no money fields; `ledger.py` computes every figure. Cross-field rules: code-efficiency claims cite `file:line`; *allocated* needs a measured share; any assumed number makes a claim *estimated*; the billing model (`metered`, `provisioned`, `per_seat`) limits how a saving can arise, so fewer queries on a provisioned instance save nothing without a size step-down backed by headroom; metered-apis is always metered and saas-seats always per seat; commitments defer a saving to renewal.
  - `query/1`: the only way to ask the ledger for a number. Fixed tables, `sum`/`count`/`avg`/`min`/`max`, up to 8 filters, 3 group-by columns and 1000 rows. No SQL or free text.
  - `usage-csv/1`: the strict eight-column CSV every non-CUR provider is mapped into. Unknown or missing columns reject the file; credits are negative cost; currencies are ISO 4217 codes.
- **Schema contract tests** with valid and invalid fixtures. Each invalid fixture names the rule it breaks and must fail for that reason, and a mutation test fails if any claim rule could be deleted without a fixture noticing.
- **Stdlib claim and query checks** (`scripts/ledger_checks.py`) mirroring `claim/1` and `query/1`, so `ledger.py` refuses malformed input without the `jsonschema` package. They share the schema fixtures: every valid fixture passes, every invalid one fails.
- **`ledger.py load`** streams an exports folder (AWS CUR 2.0 CSV, plain or gzipped; usage CSV; seat list; performance export; traffic counts) into a fresh sqlite db with per-file row and byte caps, and prints rows read, skipped and rejected per file and one amortised pre-tax subtotal per currency. Each loader keeps an allowlist of columns: account IDs and seat users are hashed, names, emails, phone numbers and billing tags never reach the db, routes become templates and SQL becomes a literal-free fingerprint. Any rejected file rolls the whole load back.
- **`ledger.py query`** runs one `query/1` file against the read-only ledger. Column names are checked against the fixed tables, every value is a bound parameter, and a money measure that would mix currencies is refused unless grouped by currency.
- **`ledger.py allocate`** prices `claim/1` files: current cost of the cited lines, the allocated share (driver / denominator from like-for-like `perf` or `traffic` queries, or the stated `assumed_share`), and the saving by billing model: metered units removed at the marginal rate, provisioned step-downs from a dated `pricing/1` snapshot only with a headroom figure (otherwise performance only, 0), per-seat removals at the seat price. Each saving is capped at its line's cost, every claim on a line allocated over 100% is rejected, commitments move the saving to `saving_deferred` from renewal, and verified and estimated totals stay separate per currency.
- **`pricing/1` snapshot check** in `ledger_checks.py`: every SKU carries price, unit, currency, date and an https source.
- **`ledger.py verify`** re-runs every cited query and allocation, marks each claim accepted, corrected (declared evidence class or reported figures differ from the recomputed ones) or rejected with a reason, and leaves rejected claims out of the totals. It reconciles attributed against billed pre-tax cost per currency, from an `attribution/1` component map or the verified claims' lines, always prints the gap and its top unattributed lines, and flags a gap above min(`--gap-pct`, `--gap-abs`), 5% and 1000 by default.
- **`references/data-sources.md`**: the inputs, the usage CSV columns, the query grammar and what a claim may contain, written for the seats.
