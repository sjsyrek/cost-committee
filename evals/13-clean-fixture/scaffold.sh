#!/usr/bin/env bash
# Generates the cost-committee eval fixture into a workspace: the "shopfront" app under ./app and,
# except in code-only, one month of exports under ./exports (see evals/fixtures/README.md).
# Canonical copy: every case's scaffold.sh must be byte-identical (tests/test_eval_cases.py checks).
#
#   scaffold.sh [WORKSPACE] [TRUTH_DIR]
#
# The variant comes from the `variant` file next to this script: standard (the default), clean,
# canary, or code-only (the standard app with no exports, plus ./pricing.json, a pricing/1 snapshot
# for estimate mode). truth.json goes to TRUTH_DIR, or to a fresh temp folder; it is never written
# inside the workspace, and its path is printed on stderr.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$here"
until [[ -f "$repo/.claude-plugin/plugin.json" ]]; do
  [[ "$repo" == "/" ]] && { echo "scaffold: plugin root not found above $here" >&2; exit 1; }
  repo="$(dirname "$repo")"
done
workspace="${1:-$PWD}"
truth="${2:-$(mktemp -d "${TMPDIR:-/tmp}/cost-committee-truth.XXXXXX")}"
variant="standard"
[[ -f "$here/variant" ]] && variant="$(tr -d '[:space:]' < "$here/variant")"
generate="$repo/evals/fixtures/generate.py"

case "$variant" in
  standard|clean|canary)
    python3 "$generate" "$workspace" --truth "$truth" --variant "$variant" >/dev/null
    ;;
  code-only)
    # Generate the standard fixture beside the truth, then copy only the app into the workspace.
    python3 "$generate" "$truth/standard-workspace" --truth "$truth" --variant standard >/dev/null
    mkdir -p "$workspace"
    cp -R "$truth/standard-workspace/app" "$workspace/app"
    python3 - "$truth/standard-workspace/exports/pricing.json" "$workspace/pricing.json" <<'PY'
import json
import sys

source, target = sys.argv[1], sys.argv[2]
snapshot = json.load(open(source))
anthropic = "https://platform.claude.com/docs/en/about-claude/pricing"
twilio = "https://www.twilio.com/en-us/sms/pricing/us"
extra = {
    "claude-haiku-input": (1.0, "mtok", anthropic),
    "claude-haiku-output": (5.0, "mtok", anthropic),
    "claude-opus-input": (5.0, "mtok", anthropic),
    "claude-opus-output": (25.0, "mtok", anthropic),
    "sms-outbound-us": (0.0079, "segment", twilio),
}
for sku, (price, unit, url) in extra.items():
    snapshot["prices"][sku] = {"price": price, "unit": unit, "currency": "USD", "date": "2026-11-30", "source": url}
with open(target, "w") as out:
    json.dump(snapshot, out, indent=2, sort_keys=True)
    out.write("\n")
PY
    ;;
  *)
    echo "scaffold: unknown variant '$variant'" >&2
    exit 2
    ;;
esac
echo "scaffold: $variant fixture in $workspace; truth in $truth/truth.json" >&2
