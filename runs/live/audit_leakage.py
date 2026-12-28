"""Audit the live runs for leakage, at no API cost.

Every live answer is in the response cache (data/<repo>/llm_cache.jsonl), keyed by model + exact prompt.
Each run is replayed with the gateway in dry-run mode: a prompt that is answered from the cache is
byte-for-byte the prompt that was sent in the live run; a prompt that is not in the cache would show up
as a miss. On the way out every prompt passes the LeakGuard (timemachine/leakguard.py), which checks it
against the full history for anything that only became visible after that step's T, and is written to a
prompt log. Finally the replayed metrics are compared with the saved run.

    .venv/Scripts/python runs/live/audit_leakage.py
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

from timemachine.cli import parse_date                      # noqa: E402
from timemachine.evaluate import replay_incremental          # noqa: E402
from timemachine.groundtruth import DAY                      # noqa: E402
from timemachine.llm import LLMGateway                       # noqa: E402

D = os.path.join(ROOT, "data", "gabrieldemarmiesse__python-on-whales")
TIMES = list(range(parse_date("2021-01-01"), parse_date("2025-01-01"), 30 * DAY))
NOTES = {"memory": "real", "note_kinds": "model_miss,model_false_alarm"}
RUNS = [  # tag, model, predictors, claude_insight options, uses a notebook
    ("off", "claude-sonnet-5-5", ["random", "kb_heuristic", "claude_insight"], {}, False),
    ("notes", "claude-sonnet-5-5", ["random", "kb_heuristic", "claude_insight"], NOTES, True),
    ("opus", "claude-opus-5-5", ["random", "kb_heuristic", "claude_insight"], {}, False),
    ("haiku_kb", "claude-haiku-5-5", ["kb_heuristic", "claude_insight"], {}, False),
    ("haiku_nokb", "claude-haiku-5-5", ["kb_heuristic", "claude_insight"], {"use_kb": False}, False),
    ("sonnet_nokb", "claude-sonnet-5-5", ["kb_heuristic", "claude_insight"], {"use_kb": False}, False),
    ("opus_nokb", "claude-opus-5-5", ["kb_heuristic", "claude_insight"], {"use_kb": False}, False),
]


def metrics(res):
    out = {}
    for x in res["results"]:
        o1 = x["output1_risky_change"]
        out[x["predictor"]] = (o1["precision"], o1["recall"], o1["f1"])
    return out


def main():
    tmp = tempfile.mkdtemp(prefix="tm_audit_")
    rows = []
    for tag, model, preds, opts, notebook in RUNS:
        saved_path = os.path.join(HERE, f"pow_{tag}.json")
        if not os.path.exists(saved_path):
            continue
        with open(saved_path, encoding="utf-8") as f:
            saved = json.load(f)
        log = os.path.join(tmp, f"{tag}.prompts.jsonl")
        llm = LLMGateway(model=model, cache_path=os.path.join(D, "llm_cache.jsonl"), mode="dry-run")
        mem = {"memory_paths": {"claude_insight": os.path.join(tmp, f"{tag}_nb.jsonl")}} if notebook else {}
        res = replay_incremental(os.path.join(D, "tm.db"), os.path.join(D, "repo"), preds, TIMES, llm=llm,
                                 options={"claude_insight": opts} if opts else None, prompt_log=log, **mem)
        calls = llm.report()["calls"]
        entries = [json.loads(l) for l in open(log, encoding="utf-8")] if os.path.exists(log) else []
        blocked = [e for e in entries if e["leak_check"] and e["leak_check"]["blocking"]]
        same = metrics(res) == metrics(saved)
        rows.append({"run": tag, "model": model, "prompts": len(entries), "from_cache": calls.get("response_cache_hits", 0),
                     "cache_misses": calls.get("dry_run", 0), "prompts_with_future_data": len(blocked),
                     "dates_after_T_mentioned": sum(bool(e["leak_check"]["info"]) for e in entries if e["leak_check"]),
                     "metrics_identical_to_saved_run": same, "log": log})
        print(json.dumps(rows[-1]))
        for e in blocked[:3]:
            print("   LEAK at T", e["T"], e["leak_check"]["blocking"][:3])
    with open(os.path.join(HERE, "audit_leakage.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)


if __name__ == "__main__":
    main()
