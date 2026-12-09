#!/usr/bin/env bash
# Live bug-finding test on python-on-whales with Claude Haiku 5.5.
# The key is read from a file the user created and exported only into this process; it is never printed.
set -euo pipefail
KEY_FILE="$HOME/.anthropic/api_key.txt"
[ -s "$KEY_FILE" ] || { echo "no key file at $KEY_FILE"; exit 2; }
export ANTHROPIC_API_KEY="$(tr -d '\r\n ' < "$KEY_FILE")"
unset ANTHROPIC_AUTH_TOKEN
export ANTHROPIC_BASE_URL=https://api.anthropic.com
cd /c/Blender/replay-validated-insights
D=data/gabrieldemarmiesse__python-on-whales
TM=(.venv/Scripts/python -c "import sys; from timemachine.cli import main; sys.argv=['tm']+sys.argv[1:]; main()")
COMMON=(gabrieldemarmiesse/python-on-whales --from 2021-01-01 --to 2025-01-01 --every-days 30
        --predictors random,kb_heuristic,claude_insight --llm live --model claude-sonnet-5-5 --token-budget 5000000 --max-cost 2.2
        --watch $D/watch.json)
mkdir -p runs/live
# 1) Claude without notes
"${TM[@]}" coverage "${COMMON[@]}" --json runs/live/pow_off.json > runs/live/pow_off.log 2>&1
# 2) Claude with Ayberk's notes from its own past mistakes (fresh notebook)
rm -f runs/live/pow_nb.jsonl runs/live/pow_nb.predictions.jsonl
"${TM[@]}" coverage "${COMMON[@]}" --memory runs/live/pow_nb.jsonl --note-kinds model_miss,model_false_alarm \
    --json runs/live/pow_notes.json > runs/live/pow_notes.log 2>&1
echo done
