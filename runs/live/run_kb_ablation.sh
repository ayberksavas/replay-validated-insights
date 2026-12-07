#!/usr/bin/env bash
# How much does the knowledge base help Claude? Each model once with the KB and once without (--no-kb:
# random review sample, no history in the prompt). The with-KB Sonnet and Opus runs are pow_off / pow_opus.
# The key is read from a file and exported only into this process; it is never printed.
set -euo pipefail
export ANTHROPIC_API_KEY="$(tr -d '\r\n ' < "$HOME/.anthropic/api_key.txt")"
unset ANTHROPIC_AUTH_TOKEN
export ANTHROPIC_BASE_URL=https://api.anthropic.com
cd "$(dirname "$0")/../.."
TM=(.venv/Scripts/python -c "import sys; from timemachine.cli import main; sys.argv=['tm']+sys.argv[1:]; main()")
COMMON=(gabrieldemarmiesse/python-on-whales --from 2021-01-01 --to 2025-01-01 --every-days 30
        --predictors kb_heuristic,claude_insight --llm live --token-budget 5000000)
run() { tag=$1; shift; "${TM[@]}" coverage "${COMMON[@]}" "$@" --json runs/live/pow_$tag.json > runs/live/pow_$tag.log 2>&1; echo "$tag done"; }
run haiku_kb    --model claude-haiku-5-5  --max-cost 0.3
run haiku_nokb  --model claude-haiku-5-5  --max-cost 0.3 --no-kb
run sonnet_nokb --model claude-sonnet-5-5 --max-cost 0.8 --no-kb
run opus_nokb   --model claude-opus-5-5   --max-cost 1.2 --no-kb
echo all-done
