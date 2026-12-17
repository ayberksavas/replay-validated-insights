#!/bin/zsh
# --context variants on python-on-whales, Claude Haiku 5.5, live; $1 cap per variant
set -e
out=runs/context
for v in diff:full-diff pairs:bug-pairs both:full-diff,bug-pairs; do
  n=${v%%:*}; c=${v#*:}
  TM_AUDIT_DIR=$PWD/runs/audit/pow_context_$n python -m timemachine.cli replay gabrieldemarmiesse/python-on-whales \
    --from 2021-01-01 --to 2025-01-01 --every-days 30 --predictors kb_heuristic,claude_insight \
    --llm live --model claude-haiku-5-5 --token-budget 3000000 --max-cost 1 --context $c \
    --json $out/pow_$n.json > $out/pow_$n.log 2>&1
  python -c "
import json,sys
l=json.load(open('$out/pow_$n.json'))['run']['llm']
print('$n', l['cost_usd'], l['calls'], l['errors'])
sys.exit(1 if l['errors'] or l['calls'].get('cost_cap_skipped') or l['calls'].get('budget_skipped') else 0)"
done
