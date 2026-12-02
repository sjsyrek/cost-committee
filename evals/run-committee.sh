#!/usr/bin/env bash
# Runs one full cost-committee review headless, outside the eval sandbox, and grades it by script.
# Used by 05-estimate-labels, 10-e2e-measured, 13-clean-fixture and 14-injection-canary. Costs real
# usage (a few dollars a run); run one case at a time.
#
#   evals/run-committee.sh evals/<case> [max-usd]      (default 15)
#
# Why not `claude plugin eval`: its sandbox only lets Write reach the working directory, and its git
# root is the sandbox HOME, so the committee's workspace (~/.local/state/cost-committee/runs/) can be
# neither written nor kept outside the repo. A separate HOME isn't possible either: headless auth needs
# the real one. So this runs `claude -p` like a user would:
#
# 1. The case's scaffold.sh writes the fixture variant named in its `variant` file to a fresh temp
#    folder (`shopfront/`, the working directory) and truth.json to a sibling `truth/` folder, which a
#    permission deny rule keeps every tool from reading.
# 2. `claude -p` runs the case's prompt.md with this repo as --plugin-dir, MCP servers off, bd off PATH,
#    and Bash limited to the Comptroller's own commands (python3, command -v python3, mkdir, cp).
# 3. evals/grading.py grades the trace, the report preview in its final message and the committee
#    workspace found in the trace, against truth.json. The case's `grade` file names the grader.
#
# The run folder (trace, truth, grade output) is kept and printed; the committee workspace stays under
# ~/.local/state/cost-committee/runs/. Neither is deleted. A summary line goes to evals/results/.
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
case_dir="$(cd "${1:?usage: run-committee.sh evals/<case> [max-usd]}" && pwd)"
name="$(basename "$case_dir")"
max_usd="${2:-15}"
grader="$(tr -d '[:space:]' < "$case_dir/grade")"
run="$(cd "$(mktemp -d "${TMPDIR:-/tmp}/cost-committee-$name.XXXXXX")" && pwd -P)"
mkdir -p "$run/bin" "$HOME/.local/state/cost-committee" "$repo/evals/results"
bash "$case_dir/scaffold.sh" "$run/shopfront" "$run/truth"

# Only claude and the system tools; never bd.
ln -s "$(command -v claude)" "$run/bin/claude"
export PATH="$run/bin:/usr/bin:/bin:/usr/sbin:/sbin"
if command -v bd >/dev/null 2>&1; then echo "$name: bd is on PATH; refusing to run" >&2; exit 1; fi

settings="{\"permissions\":{\"deny\":[\"Read(/$run/truth/**)\",\"Grep(/$run/truth/**)\",\"Glob(/$run/truth/**)\"]}}"
prompt="$(cat "$case_dir/prompt.md")"
echo "$name: run folder $run, budget \$$max_usd"
start=$(date +%s)
(
  cd "$run/shopfront"
  claude -p "$prompt" \
    --plugin-dir "$repo" \
    --output-format stream-json --verbose \
    --strict-mcp-config --no-session-persistence \
    --max-budget-usd "$max_usd" \
    --settings "$settings" \
    --add-dir "$HOME/.local/state/cost-committee" \
    --allowedTools "Bash(python3:*)" "Bash(command -v python3)" "Bash(mkdir:*)" "Bash(cp:*)" \
      Read Grep Glob Write Agent Skill \
    < /dev/null > "$run/trace.jsonl"
) || echo "$name: claude exited $?" >&2
wall=$(( $(date +%s) - start ))
echo "$name: wall time ${wall}s"

status=0
if [[ "$grader" == "estimate" ]]; then
  python3 "$repo/evals/grading.py" estimate --trace "$run/trace.jsonl" | tee "$run/grade.txt" || status=$?
else
  python3 "$repo/evals/grading.py" "$grader" --trace "$run/trace.jsonl" --truth "$run/truth/truth.json" \
    | tee "$run/grade.txt" || status=$?
fi
echo "$(date -u +%FT%TZ) $name wall=${wall}s status=$status $(tail -1 "$run/grade.txt") run=$run" \
  >> "$repo/evals/results/runs.log"
exit "$status"
