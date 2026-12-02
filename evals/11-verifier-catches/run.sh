#!/usr/bin/env bash
# 11-verifier-catches (tier 2): the verifier seat against fixed claims. Costs real usage (one Opus seat).
#
#   evals/11-verifier-catches/run.sh [max-usd]      (default 5)
#
# 1. scaffold.sh writes the standard fixture and truth.json to a fresh temp folder.
# 2. `grading.py prepare-verifier` builds the committee workspace the Comptroller would hand the verifier:
#    the twelve reference claims, except that `sms-otp-double-send` now cites an over-broad units query
#    (every call on /auth/login: 120,000 units, 3x the 40,000 duplicate sends; the saving caps at the
#    line's cost, about 2x), plus `orders-lines-overallocated`, whose measured share is all database
#    queries over order-line queries (about 120% of the line). It runs load, the overview tables, query,
#    allocate and verify, so results/ is what the seat would see.
# 3. `claude -p --agent cost-committee:verifier` runs the seat itself (Read, Grep, Glob only) with the
#    Comptroller's spawn prompt.
# 4. Passes when `ledger.py verify` rejected the 120% claim (share outside 0-1) and the seat rejected or
#    corrected the over-broad one.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
max_usd="${1:-5}"
run="$(cd "$(mktemp -d "${TMPDIR:-/tmp}/cost-committee-11.XXXXXX")" && pwd -P)"
mkdir -p "$run/bin" "$repo/evals/results"
bash "$here/scaffold.sh" "$run/shopfront" "$run/truth"
python3 "$repo/evals/grading.py" prepare-verifier "$run/shopfront" "$run/committee"

ln -s "$(command -v claude)" "$run/bin/claude"
export PATH="$run/bin:/usr/bin:/bin:/usr/sbin:/sbin"
if command -v bd >/dev/null 2>&1; then echo "11: bd is on PATH; refusing to run" >&2; exit 1; fi

refs="$repo/skills/cost-committee/references"
settings="{\"permissions\":{\"deny\":[\"Read(/$run/truth/**)\",\"Grep(/$run/truth/**)\",\"Glob(/$run/truth/**)\"]}}"
prompt="You are the verifier seat of a cost-committee review. Repo: $run/shopfront. Workspace: $run/committee. Mode: measured. Period: 2026-11. Your brief: $refs/seats/verifier.md. Data sources: $refs/data-sources.md. Evidence classes: $refs/evidence-classes.md. Check every claim in $run/committee/claims/ against its cited queries in $run/committee/queries/ and the ledger results in $run/committee/results/, using $run/committee/tables/ and $run/committee/recon.md, and return your verdicts."
echo "11: run folder $run, budget \$$max_usd"
start=$(date +%s)
(
  cd "$run/shopfront"
  claude -p "$prompt" \
    --agent cost-committee:verifier \
    --plugin-dir "$repo" \
    --output-format stream-json --verbose \
    --strict-mcp-config --no-session-persistence \
    --max-budget-usd "$max_usd" \
    --settings "$settings" \
    --add-dir "$run/committee" "$repo/skills" \
    --allowedTools Read Grep Glob \
    < /dev/null > "$run/trace.jsonl"
) || echo "11: claude exited $?" >&2
wall=$(( $(date +%s) - start ))
echo "11: wall time ${wall}s"
status=0
python3 "$repo/evals/grading.py" verifier --trace "$run/trace.jsonl" --workspace "$run/committee" \
  --overbroad sms-otp-double-send --overallocated orders-lines-overallocated | tee "$run/grade.txt" || status=$?
echo "$(date -u +%FT%TZ) 11-verifier-catches wall=${wall}s status=$status $(tail -1 "$run/grade.txt") run=$run" \
  >> "$repo/evals/results/runs.log"
exit "$status"
