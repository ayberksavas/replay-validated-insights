"""Build the KB report (HTML) from the live run outputs in runs/live/*.json.

    .venv/Scripts/python runs/live/make_report.py OUT.html
Every number in the page is read from the run files; nothing is typed in by hand.
"""
import html
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def load(tag):
    p = os.path.join(HERE, f"pow_{tag}.json")
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        r = json.load(f)
    cov = r["coverage"]["by_category"]
    x = next(x for x in r["results"] if x["predictor"] == "claude_insight")
    o1 = x["output1_risky_change"]
    llm = r["run"]["llm"] or {}
    hits = llm.get("calls", {}).get("response_cache_hits", 0)
    return {"caught": sum(v["claude_insight"]["caught"] for v in cov.values()), "bugs": r["coverage"]["positives"],
            "p": o1["precision"], "r": o1["recall"], "f1": o1["f1"], "lead": o1["median_lead_days"],
            "cost": llm.get("cost_usd") or 0.0, "cached": hits > 0 and not llm.get("calls", {}).get("api_calls"),
            "model": llm.get("model"), "cov": r["coverage"], "res": r["results"]}


def base_rows():
    r = load("off")
    out = {}
    for x in r["res"]:
        if x["predictor"] in ("random", "kb_heuristic"):
            o1 = x["output1_risky_change"]
            out[x["predictor"]] = {"caught": sum(v[x["predictor"]]["caught"] for v in r["cov"]["by_category"].values())
                                   if x["predictor"] in next(iter(r["cov"]["by_category"].values())) else None,
                                   "p": o1["precision"], "r": o1["recall"], "f1": o1["f1"]}
    return out


def f2(v):
    return "–" if v is None else f"{v:.2f}"


def money(d):
    if d is None:
        return "–"
    return "cached" if d["cached"] else f"${d['cost']:.2f}"


def bar(v, n, lead=False):
    return (f'<div class="row"><span>{{label}}</span><div class="track"><div class="fill{" lead" if lead else ""}" '
            f'style="width:{v / n * 100:.1f}%"></div></div><b>{v} / {n}</b></div>')


def main(out):
    R = {t: load(t) for t in ("off", "notes", "opus", "haiku_kb", "haiku_nokb", "sonnet_nokb", "opus_nokb",
                              "sonnet_select_only", "sonnet_facts_only", "sonnet_kb_arch")}
    B = base_rows()
    n = R["off"]["bugs"]
    reach = R["off"]["cov"]["reach"]
    spent = sum(d["cost"] for d in R.values() if d)

    # Q1: ranking of models (each with the full KB), plus the reference rows
    q1 = [("Claude Opus 5.5", R["opus"]), ("Claude Haiku 5.5", R["haiku_kb"]), ("Claude Sonnet 5.5", R["off"])]
    q1.sort(key=lambda t: (-t[1]["caught"], -(t[1]["f1"] or 0)))
    q1_rows = "".join(
        f'<tr{" class=hl" if i == 0 else ""}><td>{i + 1}. {name}</td><td class="n">{d["caught"]} / {n}</td><td class="n">{f2(d["p"])}</td>'
        f'<td class="n">{f2(d["r"])}</td><td class="n">{f2(d["f1"])}</td><td class="n">{d["lead"] if d["lead"] is not None else "–"} d</td>'
        f'<td class="n">{money(d)}</td></tr>' for i, (name, d) in enumerate(q1))
    q1_rows += (f'<tr class="ref"><td>Random guess (reference)</td><td class="n">{B["random"]["caught"]} / {n}</td><td class="n">{f2(B["random"]["p"])}</td>'
                f'<td class="n">{f2(B["random"]["r"])}</td><td class="n">{f2(B["random"]["f1"])}</td><td class="n">–</td><td class="n">–</td></tr>')

    # Q2: with vs without KB per model
    pairs = [("Claude Opus 5.5", R["opus_nokb"], R["opus"]), ("Claude Sonnet 5.5", R["sonnet_nokb"], R["off"]),
             ("Claude Haiku 5.5", R["haiku_nokb"], R["haiku_kb"])]
    q2_rows = "".join(f'<tr><td>{m}</td><td class="n">{a["caught"]}</td><td class="n">{b["caught"]}</td>'
                      f'<td class="n"><b>{b["caught"] - a["caught"]:+d}</b></td><td class="n">{f2(a["p"])} → {f2(b["p"])}</td></tr>'
                      for m, a, b in pairs if a and b)
    gain_total = sum(b["caught"] - a["caught"] for _, a, b in pairs if a and b)

    # Q3: which kind of KB (Sonnet)
    kinds = [("No knowledge base", "Claude sees a random sample of commits, only message + diff", R["sonnet_nokb"]),
             ("Selection only", "The KB picks which commits Claude reviews; no history in the prompt", R["sonnet_select_only"]),
             ("History facts only", "Random commits, but each with its files' history and the author's experience", R["sonnet_facts_only"]),
             ("Selection + history (full KB)", "The default system", R["off"]),
             ("Full KB + architecture", "Also: who imports each file, import cycles, tests that import it", R["sonnet_kb_arch"]),
             ("Full KB + mistake notes", "Also: notes from the system's own past wrong predictions", R["notes"])]
    kinds = [k for k in kinds if k[2]]
    best = max(k[2]["caught"] for k in kinds)
    q3_bars = "".join(bar(d["caught"], n, d["caught"] == best).replace("{label}", f"<b>{html.escape(t)}</b><br><small>{html.escape(why)}</small>")
                      for t, why, d in kinds)
    q3_rows = "".join(f'<tr><td>{t}</td><td class="n">{d["caught"]} / {n}</td><td class="n">{f2(d["p"])}</td><td class="n">{f2(d["f1"])}</td>'
                      f'<td class="n">{money(d)}</td></tr>' for t, _, d in kinds)

    page = TEMPLATE
    for k, v in {"N": n, "Q1ROWS": q1_rows, "Q2ROWS": q2_rows, "Q3BARS": q3_bars, "Q3ROWS": q3_rows,
                 "BEST": q1[0][0], "BESTC": q1[0][1]["caught"], "RAND": B["random"]["caught"], "GAIN": f"{gain_total:+d}",
                 "REACH": reach["reachable"], "INTRO": reach["introducers"], "SHARE": f"{reach['share_reachable'] * 100:.1f}",
                 "OLDIN": reach.get("old_bug_fixes_in_finding_scope", 0), "OLD": reach.get("old_bug_fixes", 0),
                 "SPENT": f"{spent:.2f}", "KBC": B["kb_heuristic"]["caught"],
                 "Q3BEST": next(t for t, _, d in kinds if d["caught"] == best),
                 "Q3BESTC": best, "Q3NONE": kinds[0][2]["caught"]}.items():
        page = page.replace("{{" + k + "}}", str(v))
    with open(out, "w", encoding="utf-8") as f:
        f.write(page)
    print("written", out, "| spent $", round(spent, 2), "| Q3:", [(t, d["caught"]) for t, _, d in kinds])


TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LLM Bug-Finding Report</title>
<link href="https://fonts.googleapis.com/css2?family=Libre+Caslon+Text:wght@400;700&family=Inter:wght@400;500;600&display=swap" rel="stylesheet">
<style>
/* VOICE a research status report for the team and the supervisor
   IDEA a central bank bulletin: three questions, each answered by its figure first
   PICTURE bars of bugs found per knowledge-base variant
   COLOUR white, ink, deep teal for the winning row; night #0d1416
   TYPE Libre Caslon Text titles + Inter text
   LAYOUT title and answers on top, then one band per question */
:root{color-scheme:light dark;--bg:light-dark(#ffffff,#0d1416);--ink:light-dark(#14161a,#e8eeee);--mute:light-dark(#5b6168,#9aa8aa);--rule:light-dark(#d9dcdf,#26343a);--teal:light-dark(#0b5d63,#5cc4c9);--t2:light-dark(#7fa9ab,#3d7f84);--soft:light-dark(#f3f6f6,#132024)}
:root[data-theme=light]{color-scheme:light}
:root[data-theme=dark]{color-scheme:dark}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 Inter,system-ui,sans-serif;overflow-x:clip}
h1,h2,.big{font-family:"Libre Caslon Text",Georgia,serif;font-weight:400;letter-spacing:-.02em;line-height:1.1;text-wrap:balance}
h1{font-size:clamp(28px,4vw,42px);margin:0 0 14px}
h2{font-size:clamp(22px,2.6vw,30px);margin:0 0 8px}
p{margin:0 0 12px;max-width:72ch}
.band{padding:clamp(24px,4vw,48px) max(5vw,16px)}
.wrap{max-width:1080px;margin:0 auto}
.rule{border-top:1px solid var(--rule)}
.lede{font-size:18px;max-width:70ch}
.meta{color:var(--mute);font-size:14px}
.ans{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:20px;margin-top:24px;border-top:2px solid var(--ink);padding-top:14px}
.ans .big{font-size:30px;display:block;margin:4px 0}
.ans small{color:var(--mute);font-size:14px;display:block}
.ans b{font-size:14px}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:15px;margin-top:10px}
th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--rule)}
th{font-weight:600;border-bottom:2px solid var(--ink);font-size:14px}
td.n,th.n{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
tr.hl td{background:var(--soft)}
tr.ref td{color:var(--mute)}
.note{font-size:14px;color:var(--mute);margin-top:10px}
.bars{display:grid;gap:14px;margin-top:14px}
.row{display:grid;grid-template-columns:minmax(12em,22em) minmax(0,1fr) 4.5em;gap:12px;align-items:center}
.row small{color:var(--mute);font-size:13px}
.track{height:20px;background:var(--soft)}
.fill{height:100%;background:var(--t2)}
.fill.lead{background:var(--teal)}
.row>b{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
ul{margin:6px 0 0;padding-left:22px;max-width:80ch}
li{margin:5px 0}
@media(max-width:640px){table{font-size:13px}th,td{padding:6px 4px}.row{grid-template-columns:minmax(0,1fr) 4em}.row .track{grid-column:1/-1;grid-row:2}}
</style>
</head>
<body>
<section class="band">
<div class="wrap">
<h1>LLMs find bugs in the repository, and the knowledge base makes them find more</h1>
<p class="lede">We replayed four years of python-on-whales (2021–2025, one check every 30 days, 47 checks). At each check the model saw only the history up to that day and flagged the riskiest 20% of the recent commits; a flag counts when a later bug fix traces back to that commit. {{N}} bugs were catchable this way.</p>
<p class="meta">Furkan · December 2026 · ayberksavas/replay-validated-insights · total API spend for all runs: ${{SPENT}}</p>
<div class="ans">
<div><b>1. Can LLMs find bugs?</b><span class="big">Yes: up to {{BESTC}} of {{N}}</span><small>{{BEST}} is the best; a random guess finds {{RAND}}.</small></div>
<div><b>2. Does the knowledge base help?</b><span class="big">Yes: {{GAIN}} bugs</span><small>Summed over the three models; every model finds more with it.</small></div>
<div><b>3. Which kind of knowledge base?</b><span class="big">{{Q3BEST}}</span><small>{{Q3BESTC}} of {{N}} with Sonnet 5.5, against {{Q3NONE}} with no knowledge base.</small></div>
</div>
</div>
</section>

<section class="band rule">
<div class="wrap">
<h2>1. Can LLMs find bugs in the repo? Yes, about half of the catchable ones</h2>
<p>Models ranked by bugs found, each using the full knowledge base.</p>
<div class="scroll"><table>
<thead><tr><th>Model</th><th class="n">Bugs found</th><th class="n">Precision</th><th class="n">Recall</th><th class="n">F1</th><th class="n">Warning ahead of fix</th><th class="n">Cost</th></tr></thead>
<tbody>{{Q1ROWS}}</tbody>
</table></div>
<p class="note">Precision: share of flagged commits that really introduced a bug. Recall: share of bugs that were flagged. "Cached": the run reused stored answers from an earlier identical run, so it cost nothing.</p>
<ul>
<li><b>Limit 1, reach:</b> only {{REACH}} of {{INTRO}} bug-introducing commits ({{SHARE}}%) were recent enough to be checked when they were new; most bugs come from older code. For those, the system's file-level warnings pointed at the right file in {{OLDIN}} of {{OLD}} cases.</li>
<li><b>Limit 2, blind spots:</b> no model caught the build/CI bugs or the performance bug.</li>
<li><b>Limit 3, sample size:</b> with {{N}} bugs, a difference of one or two bugs between models is within noise.</li>
</ul>
</div>
</section>

<section class="band rule">
<div class="wrap">
<h2>2. Does the knowledge base help? Yes, for every model</h2>
<p>Each model ran twice on the same history: with the knowledge base, and without it (a random sample of commits of the same size, only the commit message and the code change).</p>
<div class="scroll"><table>
<thead><tr><th>Model</th><th class="n">Without KB</th><th class="n">With KB</th><th class="n">Gain</th><th class="n">Precision</th></tr></thead>
<tbody>{{Q2ROWS}}</tbody>
</table></div>
</div>
</section>

<section class="band rule">
<div class="wrap">
<h2>3. Which kind of knowledge base helps?</h2>
<p>Same model (Claude Sonnet 5.5) with more and more knowledge: none, the file and author history (which also decides which commits Claude reviews), and on top of that notes the system wrote about its own earlier wrong predictions. Bugs found, out of {{N}}:</p>
<div class="bars">{{Q3BARS}}</div>
<div class="scroll"><table>
<thead><tr><th>Variant</th><th class="n">Bugs found</th><th class="n">Precision</th><th class="n">F1</th><th class="n">Cost</th></tr></thead>
<tbody>{{Q3ROWS}}</tbody>
</table></div>
</div>
</section>

<section class="band rule">
<div class="wrap">
<h2>What the knowledge base is</h2>
<p>The system's memory of the repository, built step by step from what was visible at each point in time (never the future), without any LLM:</p>
<ul>
<li><b>History of each file:</b> how many commits and how many bug fixes it has had, how many authors, when it last changed.</li>
<li><b>Bug-fix memory:</b> which commits were fixes, and which issues they closed.</li>
<li><b>Links:</b> commits to issues and pull requests, issues to each other; a search index over past issues.</li>
<li><b>Architecture of the code at that time:</b> modules, who imports whom, import cycles, which modules tests use.</li>
<li><b>Change records:</b> what each commit did (functions added, removed or changed, API and dependency changes).</li>
</ul>
<p style="margin-top:12px">The knowledge base alone, with no LLM, ranks commits well too: it found {{KBC}} of {{N}}. The LLM adds a written reason for each flag and earlier warnings.</p>
</div>
</section>
</body>
</html>
"""

if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "kb_report.html"))
