#!/usr/bin/env bash
# Which part of the knowledge base helps Claude? Sonnet 5.5 with one KB use at a time.
# Already measured: full KB = select+facts (pow_off), no KB (pow_sonnet_nokb), full KB + mistake notes (pow_notes).
# The key is read from a file and exported only into this process; it is never printed.
set -euo pipefail
export ANTHROPIC_API_KEY="$(tr -d '\r\n ' < "$HOME/.anthropic/api_key.txt")"
unset ANTHROPIC_AUTH_TOKEN
export ANTHROPIC_BASE_URL=https://api.anthropic.com
cd "$(dirname "$0")/../.."
TM=(.venv/Scripts/python -c "import sys; from timemachine.cli import main; sys.argv=['tm']+sys.argv[1:]; main()")
COMMON=(gabrieldemarmiesse/python-on-whales --from 2021-01-01 --to 2025-01-01 --every-days 30
        --predictors kb_heuristic,claude_insight --llm live --model claude-sonnet-5-5 --token-budget 5000000 --max-cost 0.5)
run() { tag=$1; shift; "${TM[@]}" coverage "${COMMON[@]}" "$@" --json runs/live/pow_$tag.json > runs/live/pow_$tag.log 2>&1; echo "$tag done"; }
run sonnet_select_only --kb-parts select
run sonnet_facts_only  --kb-parts facts
run sonnet_kb_arch     --kb-parts select,facts,arch
echo all-done
