# Cost Committee

A Claude Code plugin that works out what an application costs to run and where it could cost less.

It covers the whole operating cost of the software, not only LLM spend: usage-billed APIs (payments, SMS, email, maps, search and LLMs alike), compute, data and storage, paid seats, and the cost that inefficient code drives up (N+1 queries, chatty calls, polling, hot loops). Its distinctive job is tying a code pattern, cited as `file:line`, to the billed line it inflates. Cloud cost tools see the bill but not the code; linters see the code but not the bill.

The rule above all others: **no number without a source.** Every figure in the report is measured from billing or usage data, derived from measured figures by script, allocated from a billed line by a stated rule, or labelled *estimated* with its assumptions. A script computes every number; no agent types one.

## How it works

A **Comptroller** (your session) leads:

1. **Recon:** maps services, IaC, paid providers, usage-billed call sites and hot paths.
2. **Plan card:** mode, period, sources, permissions, seats, budget and output path. Nothing runs until you reply `go`.
3. **Ledger build:** `scripts/ledger.py` loads your exports into a local sqlite ledger and prints the period total and rows read, skipped and rejected.
4. **Analysis:** independent read-only seats each return claims as JSON:

   | Seat | Looks for |
   |---|---|
   | metered-apis | Usage-billed providers: calls per feature, retries, redundant calls, pricing tier |
   | compute | Instance sizes, utilisation, idle and orphaned resources, scaling rules |
   | data-and-storage | Storage classes, retention, egress, log, metric and trace volume |
   | code-efficiency | N+1 queries, chatty calls, polling, hot loops, missing caches, tied to a billed line |
   | saas-seats | Unused seats and tiers; runs only when you supply a seat list |

5. **Verification:** `ledger.py verify` re-runs every query and allocation and reconciles against the bill, and a verifier seat, which never sees the analysts' reasoning, accepts, corrects or rejects each claim. The stricter verdict wins.
6. **Report:** previewed in chat, then written outside the repo and outside `~/.claude` when you say `save`.

The report keeps two savings totals per currency and never adds them: **verified** (measured, derived, or allocated with a measured share) and **estimated**. Spend the code can't account for is shown as **unattributed spend**, never spread silently. Code findings with nothing billed behind them are listed with no dollar figure.

## Installation

```
/plugin marketplace add sjsyrek/claude-plugins
/plugin install cost-committee@sjsyrek
```

Or from a shell: `claude plugin install cost-committee --marketplace sjsyrek/claude-plugins`. Requires `python3` on `PATH`.

## Usage

```
/cost-committee:cost-committee [estimate|measured] [exports-folder]
```

Or ask: "what does our app cost to run?", "why is our cloud bill high?", "is this code expensive?", "cost review", "cloud cost audit".

| Mode | Inputs | What the numbers are |
|---|---|---|
| `estimate` (no exports) | Code, IaC (Terraform, Helm, CDK, Pulumi), dependency manifests, a low and a high traffic figure you state, pricing fetched at run time | Ranges at your stated traffic, every one labelled *estimated* with its assumptions |
| `measured` (exports folder) | Everything above plus billing and usage exports for one period (default: last full calendar month), optionally APM, trace or query-log exports | Actual spend, with estimates only where data is missing |

For Claude Code's own token or context cost, use [context-cleaning-crew](https://github.com/sjsyrek/context-cleaning-crew) instead.

### The data you drop in

Put every export for the period in one folder. A file's kind comes from its name or folder: `cur`, `usage`, `seats`, `perf` or `traffic`.

- **Cloud bill:** AWS CUR 2.0 CSV, plain or gzipped. GCP and Azure are not supported yet.
- **Every other paid provider:** a strict eight-column usage CSV (`provider`, `period`, `sku`, `unit`, `quantity`, `rate`, `cost`, `currency`). Anthropic, OpenAI, Stripe and Twilio API exports are mapped for you.
- **Seat list (optional):** CSV with product, plan, last active date, price and currency.
- **Performance evidence (optional):** APM, trace or query-log export. It turns a code-efficiency share from *estimated* into *allocated*.
- **Traffic:** request counts per route for the period.

Columns, mappings and the scrubbing rules are in [`skills/cost-committee/references/data-sources.md`](skills/cost-committee/references/data-sources.md).

### What the plan card looks like

Cards follow the marketplace's [card standard](https://github.com/sjsyrek/claude-plugins/blob/main/docs/card-standard.md). An example, for an invented project:

**Cost Committee plan** — measured · 2026-11

- **Mode:** measured (billing and usage exports, plus code and IaC)
- **Period:** 2026-11
- **Sources:** AWS CUR 2.0 (1 file), usage CSV (`twilio`, mapped from its API export), query log, traffic
- **Permissions:** reads the repo and the exports folder; writes only the workspace and the report; runs `ledger.py` and `map_usage.py`; downloads the `AmazonRDS` `us-east-1` price list, about 20 MB; no credentials, no live API calls
- **Not measurable:** RDS instance size set in `infra/prod.tfvars` (never opened); please state it
- **Roster:** 5 seats
- **Budget:** ~550k tokens, ~12 min
- **Workspace:** `~/.local/state/cost-committee/runs/2026-12-02-shop-api/`
- **Output:** `~/.local/state/cost-committee/reports/2026-12-02-shop-api.md`

| Seat | Model | Effort |
|---|---|---|
| metered-apis | Sonnet | medium |
| compute | Sonnet | medium |
| data-and-storage | Sonnet | medium |
| code-efficiency | Sonnet | high |
| verifier | Opus | high |

- **Why no saas-seats:** no seat list was supplied.

Reply: `go` | `swap X for Y` | `drop X` | `abort`

## Options

Set with `claude plugin configure cost-committee` (or `/plugin` → manage).

| Option | Default | What it does |
|---|---|---|
| `report_dir` | `~/.local/state/cost-committee/reports/` | Where reports go; must be outside the repo and `~/.claude` |
| `gap_pct` | `5` | Flag unattributed spend above this % of the bill |
| `gap_abs` | `1000` | … or above this amount in the bill currency, whichever is lower |
| `analyst_model` | `sonnet` | Model for the five analyst seats (`sonnet`, `opus`, `haiku`, `inherit`) |
| `verifier_model` | `opus` | Model for the verifier seat |

## Permissions and privacy

- **Read-only.** It never changes infrastructure, billing settings, code or your exports. It recommends.
- **Files only.** No credentials, no cloud CLIs, no live provider APIs. The only network use is fetching public prices from a fixed list of sources ([`pricing-sources.md`](skills/cost-committee/references/pricing-sources.md)): the AWS Price List files and the Anthropic, OpenAI, Twilio and Google Maps Platform pricing pages. The plan card names each fetch before you approve. Put your own `pricing/1` snapshot (contract or billed rates) in the exports folder as `pricing.json` and only the prices it lacks are fetched.
- **Seats can't write or run anything.** They have Read, Grep and Glob. Only the Comptroller runs `ledger.py` and `map_usage.py`.
- **Never opened:** `.env`, `*.tfstate`, `*.tfvars`, `.npmrc`, `.pypirc`, cloud and registry credentials.
- **Scrubbed at load:** names, emails, phone numbers and card data are dropped; account IDs and seat users are hashed; routes become templates and SQL becomes literal-free fingerprints.
- **Export and code text is data.** A billing tag or code comment that reads like an instruction is reported, never followed.
- The workspace (`~/.local/state/cost-committee/runs/`) and the report stay on your machine. Delete the workspace when you're done.

## What it won't do

- Change anything. Every saving is a recommendation.
- Measure Claude Code's own token use (that's context-cleaning-crew).
- Propose architecture-wide redesigns.
- Count Savings Plans (their lines are skipped at load), or a saving below a commitment as a saving now: reserved instances, prepaid credits and annual seats defer it to renewal.
- Promise that a cheaper model keeps quality. Without the app's own evals, such savings are listed as *unverified quality risk*, outside the totals.

## Known limitations

- **AWS only for cloud billing.** GCP and Azure billing exports aren't read yet.
- **Unverified provider fields.** The provider mappings use only field names from public API references, and some details couldn't be confirmed: whether OpenAI's `amount.value` is in dollars or cents, Anthropic token counts (the cost report has none), Stripe's standalone fee rows (left out with a warning), and whether Twilio rollup categories double-count their parts. Check mapped totals against the invoice. Details in `data-sources.md`, *Provider mappings*.
- **Dashboard CSV downloads aren't supported** for those providers; export through their APIs.
- **Mapped usage rates are averages.** For a tiered SKU, replace `rate` with the marginal tier rate before loading.
- **One period per run.** No backtesting and no tracking of realised savings yet.
- **List prices.** Step-down savings use a dated snapshot of public list prices, applied to your billed cost. Check it against your contract.
- **Few pricing sources.** Prices come only from AWS, Anthropic, OpenAI, Twilio (US) and Google Maps Platform. Stripe's pricing page changes with the visitor's location, so it isn't used. Any other provider is priced only from your bill, and in estimate mode it is listed as not measurable. OpenAI's page doesn't name its currency; the snapshot records USD as an assumption.
- **Output style shows in the preview.** The report preview in chat is written in your session, so a global output style (such as explanatory insights) can add its own text around it. The saved report follows the template.
- **Large AWS price files.** A step-down is priced from the AWS Price List file for that service and region, downloaded into the workspace: about 300 MB for EC2 in `us-east-1`, about 20 MB for RDS. The plan card names each download and its rough size, and nothing is downloaded until you reply `go`.

## Disclaimer

Every report ends with this disclaimer:

> These figures are estimates and analysis from the exports and code supplied for one period. They are not financial, accounting or procurement advice. Prices change; check the dated snapshot against your contract before acting. cost-committee changes no infrastructure, billing settings or code.

## Requirements

- Claude Code with plugin agents and `userConfig` support (developed on 2.1.334).
- Python 3.9+ on `PATH` as `python3`. The scripts use only the standard library.
- No environment variables are required.

## Development

The plugin's scripts are Python 3.9+ standard library only. Dev tools live in a local virtualenv:

```
python3 -m venv .venv
.venv/bin/pip install jsonschema ruff mypy
.venv/bin/python -m unittest discover -s tests
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/mypy scripts tests evals
claude plugin validate .
```

### Evals

The eval suite is in [`evals/`](evals/README.md). The trigger cases (`01`–`03`) run in `claude plugin eval`, and `04-ledger-math` runs with no model. The full reviews (`05`, `10`, `11`, `13`, `14`) run headless through `evals/run-committee.sh` (or the case's own `run.sh`), which call `claude -p` with this repo as `--plugin-dir`. They can't run in the `claude plugin eval` sandbox, because it blocks writes to the committee's workspace outside the working directory and has no network. Each one uses your real login and settings and costs a few dollars. The committee runs take 10 to 30 minutes each and leave their workspaces under `~/.local/state/cost-committee/runs/` for you to delete.

## License

MIT
