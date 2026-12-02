# Evidence classes

Every figure in a cost-committee report carries one of four evidence classes. The class says where the number came from. It is earned by the inputs a claim cites, not by what the seat declares. `ledger.py` recomputes *estimated* (any assumed number) and *allocated* (a measured share), and `verify` marks a claim *corrected* when the declared class differs. Between *measured* and *derived* the script keeps the seat's declaration; the verifier seat checks that one.

No number without a source. Seats never type a money figure; `ledger.py` computes every one from the cited queries, line items and pricing snapshot.

## The four classes

| Class | What it is | How a claim earns it |
|---|---|---|
| **measured** | A figure read straight from a billing or usage row | The claim cites whole billed lines (no `allocation`) and every saving input is a query over measured tables, such as a `seats_query` counting inactive seats |
| **derived** | Script arithmetic on measured figures | Units removed come from a `units_removed_query` over `usage` or `cost_lines`, such as duplicate sends counted from the usage export |
| **allocated** | A share of a measured billed line, by a stated split rule | `allocation.share_source` is `measured`: share = driver ÷ denominator, both queries over the same column of `perf` or `traffic`, result between 0 and 1 |
| **estimated** | Anything that rests on an assumption | Any assumed number: an `assumed_share`, a `reduction_fraction`, or traffic the user stated. Needs a written `assumption` naming where the number came from |

One assumed number makes the whole claim *estimated*. A measured share does not rescue an assumed reduction fraction.

Estimate mode (no exports) produces only *estimated* figures, as ranges at stated traffic. A code finding with no billed resource behind it gets no dollar figure at all.

## Headline totals

The report shows two savings totals, per currency, and **never adds them**:

- **Verified** = measured + derived + allocated, from claims the verifier accepted or corrected.
- **Estimated** = estimated claims the verifier did not reject.

Each total is split into *now* and *deferred* (see Commitments). Rejected claims are in neither total. Savings that touch AI output quality without the app's own evals behind them are *unverified quality risk*: listed, but outside both totals.

## Pricing a saving by `billing_model`

| Model | Saving method | Rule |
|---|---|---|
| `metered` | `metered_reduction` | Units removed × the line's **marginal** tier rate (the last tier reached), not the average rate. Units from a query (derived) or `reduction_fraction` × share × line quantity (estimated). |
| `provisioned` | `step_down` | Only as a size step-down: line cost × (1 − target price ÷ current price), both prices from the snapshot. Requires a cited `headroom_query` showing the smaller size fits. Fewer queries on a database that stays the same size save nothing. |
| `provisioned` | `none` | "Performance only, $0". Use this for a real inefficiency with no step-down available. |
| `per_seat` | `seat_removal` | Seats from `seats_query` × the line's cost per seat, from the renewal date if a commitment applies. |

metered-apis claims are always `metered`; saas-seats claims are always `per_seat`.

Each saving is capped at its line's cost. A claim without an `allocation` counts as 100% of every line it cites. When one line's shares across claims add up to more than 100%, only the claim with the largest saving stays; the others are rejected as overlapping.

## Commitments

Reserved instances, prepaid credits, minimum spend and annual terms are already paid. Below a commitment the saving is **$0 now**; `ledger.py` records it as `saving_deferred` from `renewal_date`.

- A reserved instance that looks idle is not a saving this month. Its line type is `reserved` or `ri_fee`; claim it with a `commitment` and the RI's end date.
- An annual seat plan saves nothing until renewal.
- Savings Plans are out of v0.1. Their lines are skipped at load.

## Money basis

- Amortised, pre-tax, in the bill currency. Tax, credits, refunds and RI fees are their own charge types.
- One subtotal per currency. Currencies are never summed or converted.
- Prices are data: only the Comptroller fetches them, from fixed URLs, into a dated `pricing/1` snapshot. The billed rate is preferred over list price.

## Labelling in the report

Every figure shows its class as a tag (`measured`, `derived`, `allocated`, `estimated`) and the query paths it rests on. An estimated figure shows its assumption beside it. A figure with no tag is a bug.
