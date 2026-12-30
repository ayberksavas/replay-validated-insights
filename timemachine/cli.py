import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

from .evaluate import replay, replay_incremental
from .gitutil import require_repo, GitError
from .groundtruth import DAY
from .heuristics import KBBugs, KBChange, KBHeuristic, LargestChange
from .ingest_git import ingest_git
from .ingest_github import ingest_github
from .predictor import RandomBaseline, MostChangedFiles
from .snapshot import export_snapshot

BASELINES = ["random", "most_changed_files", "largest_change", "kb_heuristic", "kb_change", "kb_bugs"]
IN_PROCESS = {p.name: p for p in (RandomBaseline, MostChangedFiles, LargestChange, KBHeuristic, KBChange, KBBugs)}


def parse_date(s):
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp())


def day(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


def add_replay_args(p, demo=False):
    p.add_argument("slug"); p.add_argument("--workdir", default="data")
    p.add_argument("--from", dest="start", required=True); p.add_argument("--to", dest="end", required=True)
    p.add_argument("--every-days", type=int, default=60 if demo else 30)
    p.add_argument("--window-days", type=int, default=180); p.add_argument("--lookback-days", type=int, default=30)
    p.add_argument("--predictors", default=",".join(BASELINES + (["claude_insight"] if demo else [])),
                   help="comma list of: random, most_changed_files, largest_change, kb_heuristic, kb_change, kb_bugs, kb_history (nextchange), kb_learned, claude_insight")
    p.add_argument("--llm", choices=["auto", "live", "dry-run"], default="auto",
                   help="claude_insight: live API calls, or dry-run (no calls; falls back to the KB heuristic). "
                        "auto = live if Anthropic credentials are found")
    p.add_argument("--model", default=None, help="Claude model for claude_insight (default claude-opus-5-5)")
    p.add_argument("--token-budget", type=int, default=300_000, help="stop calling Claude after this many tokens")
    p.add_argument("--max-cost", type=float, default=None, metavar="USD", help="stop calling Claude once this many dollars are spent")
    p.add_argument("--kb-parts", default=None, metavar="P1,P2",
                   help="claude_insight: which KB uses are on: select (KB picks the commits Claude reviews), facts (file and "
                        "author history in the prompt), arch (architecture of the code at T in the prompt)")
    p.add_argument("--review", choices=["top", "all"], default="top",
                   help="claude_insight: top = Claude reviews the heuristic's top half (at most 12 per step, default); "
                        "all = it reads every code commit of the step (costs more tokens)")
    p.add_argument("--blend", type=float, default=None, metavar="W",
                   help="claude_insight: rank-average Claude's risk (weight W) with the heuristic score (1-W) over the "
                        "reviewed commits; default = Claude's risk alone")
    p.add_argument("--evidence", action="store_true",
                   help="claude_insight: richer history in each packet (function-level changes and fixes, earlier fixes in "
                        "the same functions, bugs already traced to the commit, files usually changed with it that were "
                        "left out, PR / issue context, what earlier fixes in the same functions changed, reviewer "
                        "comments) and every changed function shown whole")
    p.add_argument("--deep", action="store_true",
                   help="claude_insight at full strength: --evidence with the bug knowledge base (similar past bugs), "
                        "structured answers, Claude reads every code commit, and a model learned on closed outcomes "
                        "combines its answers with the knowledge base (compare with kb_learned)")
    p.add_argument("--change-history", action="store_true",
                   help="claude_insight, nextchange: Claude picks from the files that similar past work changed (kb_history) "
                        "instead of the plain text match (kb_heuristic)")
    p.add_argument("--structured", action="store_true",
                   help="claude_insight: answer kind / risky areas / incomplete / resembles-a-past-bug besides the scores")
    p.add_argument("--scorer", choices=["llm", "learned"], default="llm",
                   help="claude_insight: llm = Claude's score orders the commits; learned = a model fitted on closed "
                        "outcomes combines Claude's answers with the knowledge base")
    p.add_argument("--anonymize", default=None, metavar="TERMS",
                   help="claude_insight: mask these comma-separated names (package, owner) and PR numbers in prompts")
    p.add_argument("--context", default=None, metavar="C1,C2",
                   help="claude_insight: more evidence per commit: full-diff (the whole diff, capped), bug-pairs (earlier "
                        "bug-introducing commits and their fixes for the same files)")
    p.add_argument("--no-kb", action="store_true", help="claude_insight without the knowledge base: a random sample of commits "
                                                        "to review and no history in the prompt (control run)")
    p.add_argument("--memory", default=None, metavar="NOTEBOOK",
                   help="claude_insight: read/write dated insight notes in this per-repo JSONL notebook and put the "
                        "relevant ones in its prompts (a notebook with notes newer than the first T is refused)")
    p.add_argument("--memory-mode", choices=["real", "generic", "shuffled"], default="real",
                   help="with --memory: real = the notes as written; generic / shuffled = placebo controls with the same "
                        "notes retrieved but no facts / another file's facts (use a separate notebook path)")
    p.add_argument("--note-kinds", default=None, metavar="K1,K2",
                   help="with --memory: only retrieve these note kinds (file_hotspot, model_miss, model_false_alarm); "
                        "default all. model_* notes are the system's own past mistakes, from its stored predictions")
    p.add_argument("--keep-dup-markers", action="store_true",
                   help="do not redact 'duplicate of #N' from Output 3 queries (they leak the answer)")
    p.add_argument("--json", dest="json_out", help="write the full result as JSON")
    p.add_argument("--labels", choices=["keyword", "strict", "named"], default="keyword",
                   help="ground truth for `replay`: strict drops style/docs/CI fixes and mechanical introducers; named counts only commits a later "
                        "message names as the cause, e.g. Regression in <sha> (docs/GROUND_TRUTH.md)")
    p.add_argument("--szz", choices=["basic", "meta"], default="basic",
                   help="how a bug fix is traced back to the commits that caused it: basic SZZ, or meta (skips commits that "
                        "only reformatted or moved code and follows moved lines); used by the oracle and by the sandbox")
    p.add_argument("--sandbox", choices=["process", "docker"], default="process",
                   help="process: local isolated python + jail; docker: the same worker in a container with no network")
    p.add_argument("--docker-image", default=None, help="image for --sandbox docker (default python:3.12-slim)")


def make_llm(a, d, names):
    if "claude_insight" not in names:
        return None
    from .llm import LLMGateway, DEFAULT_MODEL
    return LLMGateway(model=a.model or DEFAULT_MODEL, cache_path=os.path.join(d, "llm_cache.jsonl"),
                      budget_tokens=a.token_budget, mode=a.llm, max_cost_usd=a.max_cost)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) > 1 and sys.argv[1] == "audit":      # tm audit DIR... --db tm.db [--canary X]
        from .audit import main as audit_main
        raise SystemExit(audit_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "canary":     # tm canary SRC_DB DST_DB TOKEN
        from .audit import plant_canary
        n = plant_canary(*sys.argv[2:5])
        raise SystemExit(f"planted {sys.argv[4]!r} in {n} rows of {sys.argv[3]}")
    ap = argparse.ArgumentParser(prog="tm")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("ingest", help="clone/fetch + ingest a repo (owner/name); incremental on re-runs")
    i.add_argument("slug"); i.add_argument("--workdir", default="data"); i.add_argument("--no-github", action="store_true")
    i.add_argument("--full", action="store_true", help="re-fetch all GitHub data instead of only what changed")
    r = sub.add_parser("replay", help="replay history and score predictors (incremental + sandboxed by default)")
    add_replay_args(r)
    r.add_argument("--mode", choices=["incremental", "rebuild"], default="incremental")
    dm = sub.add_parser("demo", help="incremental sandboxed replay with a live timeline and an HTML report")
    add_replay_args(dm, demo=True)
    dm.add_argument("--html", help="report path (default data/<slug>/demo_report.html)")
    dm.add_argument("--no-code-snapshot", action="store_true", help="do not keep a git snapshot of the code at T in the featured sandbox")
    dm.add_argument("--quiet", action="store_true", help="no per-step timeline")
    nc = sub.add_parser("nextchange", help="Output 8: predict the next code change (files + patch) for issues/PRs, "
                                          "scored against the real commit")
    add_replay_args(nc, demo=True)
    nc.set_defaults(predictors="random,most_changed_files,kb_heuristic,kb_history,claude_insight")   # largest_change only ranks commits
    nc.add_argument("--kinds", default="issue", help="comma list: issue (issue a commit closed), pr (PR description)")
    nc.add_argument("--limit", type=int, default=None, help="score at most this many tasks")
    nc.add_argument("--top-k", type=int, default=10)
    nc.add_argument("--quiet", action="store_true")
    nc.add_argument("--html", help="report path (default data/<slug>/nextchange_report.html)")
    kc = sub.add_parser("kbcompare", help="does the knowledge base help Claude solve issues? Same tasks, model and candidate files "
                                          "with no KB, index facts, the wiki, a shuffled wiki (placebo), and candidate files the KB adds")
    kc.add_argument("slug"); kc.add_argument("--workdir", default="data")
    kc.add_argument("--from", dest="start", required=True); kc.add_argument("--to", dest="end", required=True)
    kc.add_argument("--arms", default="none,index,wiki,shuffled,more,files,wiki+files")
    kc.add_argument("--kinds", default="issue", help="comma list: issue, pr")
    kc.add_argument("--limit", type=int, default=None, help="only the latest N tasks")
    kc.add_argument("--knowledge-chars", type=int, default=6000, help="most knowledge per request, in characters")
    kc.add_argument("--extra-files", type=int, default=4, help="candidates the arms more, files and wiki+files add to the first 8")
    kc.add_argument("--code-chars", type=int, default=200_000, help="whole source files the arms full and max start with, in characters; Claude can ask for the rest")
    kc.add_argument("--retry", action="store_true", help="when an edit of Claude's patch does not apply, show it why and let it answer once more (all arms)")
    kc.add_argument("--run-tests", action="store_true", help="also run the real fix's tests on every patch, in a container (needs Docker, no extra Claude calls)")
    kc.add_argument("--detail-days", type=int, default=365, help="see `tm watch`")
    kc.add_argument("--llm", choices=["auto", "live", "dry-run"], default="auto")
    kc.add_argument("--model", default="claude-haiku-5-5")
    kc.add_argument("--token-budget", type=int, default=5_000_000)
    kc.add_argument("--max-cost", type=float, default=1.0, metavar="USD", help="stop calling Claude once this many dollars are spent (default 1)")
    kc.add_argument("--json", dest="json_out", help="write the full result as JSON (default data/<slug>/kbcompare.json)")
    kc.add_argument("--sandbox", choices=["process", "docker"], default="process")
    kc.add_argument("--docker-image", default=None)
    kc.add_argument("--quiet", action="store_true")
    kt = sub.add_parser("kbtests", help="score the patches of a saved `tm kbcompare` result by running the real fixes' tests (Docker, no Claude calls)")
    kt.add_argument("slug"); kt.add_argument("--workdir", default="data")
    kt.add_argument("--result", required=True, help="JSON written by `tm kbcompare`")
    kt.add_argument("--json", dest="json_out", help="write the result with the test scores here (default: next to --result, *_tested.json)")
    kt.add_argument("--jobs", type=int, default=4, help="containers at the same time")
    cv = sub.add_parser("coverage", help="which bugs are caught / missed by type, which are out of reach, and recall per "
                                         "review budget (tokens)")
    add_replay_args(cv)
    cv.add_argument("--watch", default=None, metavar="WATCH_JSON",
                    help="a `tm watch` result for the same repo: also check old bugs against the systemic findings")
    w = sub.add_parser("watch", help="run the monitoring system (Watcher, architecture, systemic findings, Writer wiki) "
                                     "through history in the sandbox and score its findings")
    w.add_argument("slug"); w.add_argument("--workdir", default="data")
    w.add_argument("--from", dest="start", required=True); w.add_argument("--to", dest="end", required=True)
    w.add_argument("--every-days", type=int, default=90); w.add_argument("--window-days", type=int, default=180)
    w.add_argument("--detail-days", type=int, default=365,
                   help="commits older than this before the first step get a numstat-only change record (no diff)")
    w.add_argument("--wiki", default=None, help="mirror the Writer's wiki here (default data/<slug>/wiki)")
    w.add_argument("--json", dest="json_out", help="write the full result as JSON")
    w.add_argument("--sandbox", choices=["process", "docker"], default="process")
    w.add_argument("--docker-image", default=None)
    w.add_argument("--quiet", action="store_true")
    w.add_argument("--verify-top", type=int, default=0,
                   help="at each step the Writer writes a test for this many of the riskiest recent commits; the host runs "
                        "it in a locked-down container at the commit's parent, at T and at the real fix (needs Docker + Claude)")
    w.add_argument("--verify-image", default=None, help="image with the project's runtime dependencies (default: python 3.12 + pytest)")
    w.add_argument("--llm", choices=["auto", "live", "dry-run"], default="auto")
    w.add_argument("--model", default=None)
    w.add_argument("--token-budget", type=int, default=200_000)
    s = sub.add_parser("snapshot", help="export the code as of T into a fresh repo (no future history)")
    s.add_argument("slug"); s.add_argument("--workdir", default="data")
    s.add_argument("--at", required=True); s.add_argument("--out", required=True)
    s.add_argument("--history", action="store_true", help="keep the real commits up to T")
    a = ap.parse_args()
    d = os.path.join(a.workdir, a.slug.replace("/", "__")); os.makedirs(d, exist_ok=True)
    repo, db = os.path.join(d, "repo"), os.path.join(d, "tm.db")
    if a.cmd == "ingest":
        try:
            require_repo(repo)
            subprocess.run(["git", "-C", repo, "fetch", "--quiet", "--prune", "origin"], check=True)
        except GitError:
            if os.path.isdir(repo) and os.listdir(repo):
                raise SystemExit(f"{repo} exists, is not empty and is not a git clone; remove it first")
            os.makedirs(repo, exist_ok=True)
            subprocess.run(["git", "clone", "--quiet", f"https://github.com/{a.slug}.git", repo], check=True)
        print("commits:", ingest_git(repo, db))
        if not a.no_github:
            ingest_github(a.slug, db, full=a.full)
        return
    if a.cmd == "snapshot":
        sha = export_snapshot(repo, parse_date(a.at), a.out, history=a.history)
        print(f"{a.out}: tree of {sha} (last commit at or before {a.at})")
        return
    if a.cmd == "watch":
        return run_watch(a, d, repo, db)
    if a.cmd == "kbcompare":
        return run_kbcompare(a, d, repo, db)
    if a.cmd == "kbtests":
        with open(a.result, encoding="utf-8") as f:
            res = json.load(f)
        run_fix_tests(d, repo, db, res, a.jobs)
        out = a.json_out or os.path.splitext(a.result)[0] + "_tested.json"
        with open(out, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=2, default=str)
        print(f"json: {os.path.abspath(out)}")
        return
    names = [n.strip() for n in a.predictors.split(",") if n.strip()]
    if a.cmd == "nextchange":
        from .nextchange import replay_next_change, Console as ChangeConsole
        llm = make_llm(a, d, names)
        con = ChangeConsole(featured=names[-1], quiet=a.quiet, db_path=db, repo=repo)
        print(f"\n== NEXT CODE CHANGE ==  {a.slug}  {a.start} -> {a.end} | kinds: {a.kinds} | predictors: {', '.join(names)}"
              + (f" | Claude: {llm.model}, {llm.mode}" if llm else ""))
        res = replay_next_change(db, repo, names, parse_date(a.start), parse_date(a.end),
                                 kinds=tuple(x.strip() for x in a.kinds.split(",")), k=a.top_k, limit=a.limit, llm=llm,
                                 options={"claude_insight": {"change_history": True}} if a.change_history else None,
                                 on_task=con.task, runtime=a.sandbox, image=a.docker_image)
        con.footer(res)
        from .report import render_nextchange_html
        html_path = a.html or os.path.join(d, "nextchange_report.html")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(render_nextchange_html(res, con.records, a.slug, vars(a), featured=names[-1]))
        print(f"\nreport: {os.path.abspath(html_path)}")
        if a.json_out:
            with open(a.json_out, "w", encoding="utf-8") as f:
                json.dump({**res, "tasks": con.records}, f, indent=2, default=str)
        return
    if a.labels != "keyword" and a.cmd != "replay":
        raise SystemExit("--labels strict / named works with `tm replay` only; rescore other saved runs with python -m timemachine.rescore")
    times = list(range(parse_date(a.start), parse_date(a.end), a.every_days * DAY))
    redact = not a.keep_dup_markers
    if a.cmd == "replay" and a.mode == "rebuild":
        out = [replay(db, repo, IN_PROCESS[n](), times, window_days=a.window_days, lookback_days=a.lookback_days,
                      redact=redact, szz=a.szz, labels=a.labels) for n in names if n in IN_PROCESS]
        print(json.dumps(out, indent=2))
        return
    llm = make_llm(a, d, names)
    mem = {"memory_paths": {"claude_insight": a.memory}, "options": {"claude_insight": {"memory": a.memory_mode, **({"note_kinds": a.note_kinds} if a.note_kinds else {})}}} if a.memory else {}
    if a.review == "all" or a.blend is not None:
        mem.setdefault("options", {}).setdefault("claude_insight", {}).update(
            review_all=(a.review == "all"), **({"blend": a.blend} if a.blend is not None else {}))
    if a.context:
        parts = {x.strip() for x in a.context.split(",") if x.strip()}
        if parts - {"full-diff", "bug-pairs"}:
            raise SystemExit(f"--context knows full-diff and bug-pairs; got {a.context!r}")
        if "full-diff" in parts and (a.evidence or a.deep):
            raise SystemExit("--context full-diff and --evidence / --deep each choose how the diff is shown; use one")
        mem.setdefault("options", {}).setdefault("claude_insight", {}).update(
            full_diff="full-diff" in parts, bug_pairs="bug-pairs" in parts)
    if a.no_kb:   # control run: Claude without the knowledge base (random review sample, no history in packets)
        mem.setdefault("options", {}).setdefault("claude_insight", {})["use_kb"] = False
    if a.anonymize:
        mem.setdefault("options", {}).setdefault("claude_insight", {})["anonymize"] = a.anonymize
    opts = mem.setdefault("options", {})
    opts.setdefault("kb_learned", {})["window_days"] = a.window_days   # its labels use the replay's truth window
    if a.deep:
        a.evidence, a.structured, a.scorer = True, True, "learned"
        opts.setdefault("claude_insight", {})["review_all"] = True
    if a.structured:
        opts.setdefault("claude_insight", {})["structured"] = True
    if a.scorer == "learned":
        opts.setdefault("claude_insight", {}).update(scorer="learned", learn_window=a.window_days)
    if a.evidence:   # more history per packet, and room for the context lines of the diff
        mem.setdefault("options", {}).setdefault("claude_insight", {}).update(
            evidence=True, diff_context=True, whole_functions=True, diff_lines=100, per_file=40)
    if a.kb_parts:  # which part of the KB helps: select, facts, arch (comma list; parts not named are off)
        parts = {x.strip() for x in a.kb_parts.split(",")}
        mem.setdefault("options", {}).setdefault("claude_insight", {}).update(
            kb_select="select" in parts, kb_facts="facts" in parts, arch_context="arch" in parts)
        if "arch" in parts:
            mem["code_snapshot"] = {"claude_insight"}
    if a.cmd == "coverage":
        from .coverage import bug_coverage, render
        res = replay_incremental(db, repo, names, times, window_days=a.window_days, lookback_days=a.lookback_days,
                                 redact=redact, llm=llm, runtime=a.sandbox, image=a.docker_image, szz=a.szz, **mem)
        watch_steps = None
        if a.watch:
            with open(a.watch, encoding="utf-8") as f:
                watch_steps = json.load(f)["steps"]
        cov = bug_coverage(db, repo, res, window_days=a.window_days, lookback_days=a.lookback_days, watch_steps=watch_steps,
                           szz=a.szz)
        print(render(cov))
        res = {"coverage": cov, "results": res["results"], "run": res["run"]}
    elif a.cmd == "replay":
        res = replay_incremental(db, repo, names, times, window_days=a.window_days, lookback_days=a.lookback_days,
                                 redact=redact, llm=llm, runtime=a.sandbox, image=a.docker_image, szz=a.szz, labels=a.labels, **mem)
        print(json.dumps(res["results"], indent=2)); print(json.dumps(res["run"], indent=2))
    else:
        from .report import Console, render_html
        con = Console(db, featured=names[-1], quiet=a.quiet)
        con.header(a, names, llm, times)
        res = replay_incremental(db, repo, names, times, window_days=a.window_days, lookback_days=a.lookback_days,
                                 redact=redact, llm=llm, code_snapshot=set() if a.no_code_snapshot else {names[-1]}, on_step=con.step, probe=True,
                                 runtime=a.sandbox, image=a.docker_image, szz=a.szz, **mem)
        con.footer(res)
        html = a.html or os.path.join(d, "demo_report.html")
        with open(html, "w", encoding="utf-8") as f:
            f.write(render_html(res, slug=a.slug, args=vars(a), subjects=con.subj))
        print(f"\nreport: {os.path.abspath(html)}")
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=2, default=str)


def run_watch(a, d, repo, db):
    import shutil
    from .watch import watch, save
    wiki = a.wiki or os.path.join(d, "wiki")
    if os.path.isdir(wiki):
        shutil.rmtree(wiki)          # the wiki is rebuilt from the replay; it is the Writer's output for this run
    times = list(range(parse_date(a.start), parse_date(a.end), a.every_days * DAY))
    print(f"\n== WATCH ==  {a.slug}  {a.start} -> {a.end} every {a.every_days}d | sandbox: {a.sandbox} | wiki: {wiki}")

    def on_step(st):
        if a.quiet:
            return
        c = st["writer"]["check"]
        print(f"{day(st['T'])}  +{st['new_records']:>5} change records  {st['arch'] and st['arch']['parsed'] or 0:>4} modules parsed  "
              f"findings +{len(st['new_findings'])}/-{len(st['resolved'])} (open {len(st['open'])})  "
              f"wiki {st['writer']['pages_rewritten']}/{st['writer']['pages']} pages  "
              f"self-check {'ok' if c['ok'] else 'FAILED'}  {st['step_seconds']}s")
        for f in st["new_findings"][:3]:
            print(f"      new {f['kind']}: {f['claim'][:110]}")

    llm = None
    if a.verify_top:
        from .llm import LLMGateway, DEFAULT_MODEL
        llm = LLMGateway(model=a.model or DEFAULT_MODEL, cache_path=os.path.join(d, "llm_cache.jsonl"),
                         budget_tokens=a.token_budget, mode=a.llm)
        print(f"verification: top {a.verify_top} risky commits per step | Claude {llm.model} ({llm.mode})")
    res = watch(db, repo, times, window_days=a.window_days, title=a.slug, wiki_dir=wiki, runtime=a.sandbox,
                image=a.docker_image, detail_days=a.detail_days, on_step=on_step, llm=llm, verify_top=a.verify_top,
                verify_image=a.verify_image)
    if res.get("verification"):
        v = res["verification"]
        print(f"\nwriter test checks: {v['tests_written']} test(s) for {v['flagged']} flagged commit(s), {v['revised']} revised "
              f"after an error; outcomes {v['outcomes']}; {v['container_runs']} container run(s)")
    sc = res["scores"]
    print("\nsystemic findings vs bug fixes in the next", a.window_days, "days (lift > 1 = better than random files):")
    for k, v in sc["by_kind"].items():
        print(f"  {k:<16} {v['finding_steps']:>4} finding-steps  hit {v['hit_rate']}  chance {v['expected_by_chance']}  "
              f"lift {v['lift']}  new: {v['new_findings']} (lift {v['new_lift']})  lead {v['median_lead_days']}d")
    print("  overall:", sc["overall"])
    print("writer self-checks:", res["writer_checks"])
    print("time in sandbox (s):", res["system"]["seconds"], "| wall:", res["wall_seconds"], "s")
    out = a.json_out or os.path.join(d, "watch.json")
    save(res, out)
    print(f"wiki: {os.path.abspath(os.path.join(wiki, 'index.md'))}\njson: {os.path.abspath(out)}")


def run_fix_tests(d, repo, db, res, jobs=4):
    from .fixtests import FixTests, ensure_images, render_tests, score_by_tests
    ensure_images()
    print(render_tests(score_by_tests(FixTests(db, repo), res, os.path.join(d, "fixtests.json"), jobs)))


def run_kbcompare(a, d, repo, db):
    from .kbcompare import compare_knowledge, print_task, render
    if a.run_tests:             # find out before paying for the patches, not after
        from .fixtests import ensure_images
        ensure_images()
    split = lambda s: tuple(x.strip() for x in s.split(",") if x.strip())
    llm = make_llm(a, d, ["claude_insight"])
    print(f"\n== KNOWLEDGE COMPARISON ==  {a.slug}  {a.start} -> {a.end} | arms: {a.arms} | Claude: {llm.model}, {llm.mode}")
    seen = []

    def on_task(row):
        seen.append(row)
        if not a.quiet:
            print_task(row, len(seen))

    res = compare_knowledge(db, repo, parse_date(a.start), parse_date(a.end), arms=split(a.arms), kinds=split(a.kinds), limit=a.limit,
                            llm=llm, options={"knowledge_chars": a.knowledge_chars, "extra_files": a.extra_files, "patch_retry": a.retry, "code_chars": a.code_chars}, title=a.slug, detail_days=a.detail_days,
                            on_task=on_task, runtime=a.sandbox, image=a.docker_image)
    print(render(res))
    out = a.json_out or os.path.join(d, "kbcompare.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=2, default=str)
    print(f"json: {os.path.abspath(out)}")
    if a.run_tests:             # after the patches are saved, so nothing paid for can be lost
        run_fix_tests(d, repo, db, res)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=2, default=str)


if __name__ == "__main__":
    main()
