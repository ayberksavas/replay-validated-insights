#!/bin/zsh
# usage: run.sh <slug> <tag> <from> <to>   — off, memory (model notes), generic, shuffled; Haiku 5.5, live
set -e
slug=$1; tag=$2; from=$3; to=$4; out=runs/model_notes
common=(replay $slug --from $from --to $to --every-days 30 --predictors kb_heuristic,claude_insight
        --llm live --model claude-haiku-5-5 --token-budget 2000000)
kinds=model_miss,model_false_alarm
tm $common --json $out/${tag}_off.json                                                              > $out/${tag}_off.log 2>&1
tm $common --memory $out/${tag}_nb_on.jsonl --note-kinds $kinds --json $out/${tag}_on.json         > $out/${tag}_on.log 2>&1
tm $common --memory $out/${tag}_nb_generic.jsonl --note-kinds $kinds --memory-mode generic --json $out/${tag}_generic.json   > $out/${tag}_generic.log 2>&1
tm $common --memory $out/${tag}_nb_shuffled.jsonl --note-kinds $kinds --memory-mode shuffled --json $out/${tag}_shuffled.json > $out/${tag}_shuffled.log 2>&1
echo "$tag done"
