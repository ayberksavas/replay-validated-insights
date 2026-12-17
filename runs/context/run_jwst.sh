#!/bin/zsh
# jwst, Claude Haiku 5.5: bug-pairs and both. Free size check, then live ($2 cap each), then blend 0.3 (fixed beforehand).
set -e
out=runs/context
go(){ name=$1; llm=$2; shift 2
  TM_AUDIT_DIR=$PWD/runs/audit/jwst_context_$name python -m timemachine.cli replay spacetelescope/jwst \
    --from 2021-01-01 --to 2025-01-01 --every-days 30 --predictors kb_heuristic,claude_insight \
    --llm $llm --model claude-haiku-5-5 --token-budget 20000000 --max-cost 2 "$@" \
    --json $out/jwst_$name.json > $out/jwst_$name.log 2>&1; }
go dry_pairs dry-run --context bug-pairs
go dry_both dry-run --context full-diff,bug-pairs
python - <<'P'
import json,sys
bad=False
for n in ('dry_pairs','dry_both'):
    r=json.load(open(f'runs/context/jwst_{n}.json'))
    x=[x for x in r['results'] if x['predictor']=='claude_insight'][0]['sandbox']
    st=x.get('predictor_stats') or x
    cost=st['prompt_chars']/2/1e6*0.10
    print(n,'requests',st['requests'],'chars',st['prompt_chars'],'max',st['max_request_chars'],'pairs',st.get('bug_pairs_sent'),'est $',round(cost,2),flush=True)
    bad|=st['max_request_chars']>180_000 or cost>1.8
sys.exit(1 if bad else 0)
P
for v in pairs:bug-pairs both:full-diff,bug-pairs; do n=${v%%:*}
  go $n live --context ${v#*:}
  python - $n <<'P'
import json,sys
l=json.load(open(f'runs/context/jwst_{sys.argv[1]}.json'))['run']['llm']
print(sys.argv[1],l['cost_usd'],l['calls'],l['usage'],l['errors'],flush=True)
sys.exit(1 if l['errors'] or l['calls'].get('cost_cap_skipped') or l['calls'].get('budget_skipped') else 0)
P
done
go blend_before dry-run --blend 0.3
go blend_pairs dry-run --blend 0.3 --context bug-pairs
go blend_both dry-run --blend 0.3 --context full-diff,bug-pairs
echo done
