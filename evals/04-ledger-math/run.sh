#!/usr/bin/env bash
# 04-ledger-math (tier 1, no model): ledger.py load, allocate and verify on a fresh standard fixture must
# reproduce truth.json to the cent: period totals per currency, every reference claim's saving (planted
# savings exact, decoys 0) and the 8% reconciliation gap. Free; run it any time.
#
#   evals/04-ledger-math/run.sh
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
run="$(mktemp -d "${TMPDIR:-/tmp}/cost-committee-04.XXXXXX")"
bash "$here/scaffold.sh" "$run/workspace" "$run/truth"
python3 "$here/../grading.py" ledger-math "$run/workspace" "$run/truth/truth.json"
