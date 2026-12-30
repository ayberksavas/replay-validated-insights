"""Does the knowledge base help the LLM solve issues? The same model, tasks and candidate files, four prompts.

For each task (an issue a real commit closed; see nextchange.py) at T = one second before the commit:
- none      the task and the code only
- index     + facts from the KnowledgeBase index (file history, similar past issues)
- wiki      + the sections of the Writer's wiki that match the task
- shuffled  + unrelated wiki sections of the same kinds and lengths (placebo)
Those four get the same 8 candidate files from a search of the code. Three more get 4 extra candidates:
- files       the KB suggests them (changed for earlier commits and issues with similar words, kb/suggest.py), no knowledge text
- wiki+files  the same files, and the wiki sections
- more        the code search's own next 4 (control: is a longer list enough?), no knowledge text
And two get lessons that Claude itself wrote from each past bug fix, step by step (system/lessons.py):
- lessons           the lessons that match the task
- lessons-shuffled  + lessons of unrelated fixes (placebo)
The last three may ask once for code they were not shown, before they write the patch:
- ask           no knowledge: is the missing code the problem?
- kb2           KB v2: the real code of similar past changes, who uses the code, and past changes to what Claude asks for
- kb2-shuffled  the same with unrelated past changes (placebo)
And two without any saving of tokens (fullcontext.py), where Claude may ask as often as it wants:
- full          whole source files, no KB
- max           the same and everything the KB has: past changes, lessons, wiki, index facts, notes, and more on request
Claude picks the files to change and writes the patch; both are scored against the real commit.

All arms run in ONE sandbox, one after the other at the same T, so they share the wiki, the code and the
first 8 candidate files. A task counts only when Claude
answered in every arm, and a task without a patch scores 0 on the patch, so all arms are averaged over the
same tasks. "wiki beats none" alone could be the effect of a longer prompt; "wiki beats shuffled" is the
evidence that what the wiki says matters.

Host only: it reads the full history. Never copied into a sandbox.
"""
import random
import re
import statistics
import time
from collections import Counter

from .gitutil import run_git
from .insight import KNOWLEDGE, KNOWLEDGE_ARMS
from .nextchange import changed_lines, day, mine_tasks, safe_start, score
from .store import connect

METRICS = ("hit@1", "hit@3", "recall@5", "mrr", "patch_f1")
PAIRS = (("wiki", "none"), ("wiki", "shuffled"), ("wiki", "index"), ("index", "none"), ("shuffled", "none"),
         ("files", "none"), ("files", "more"), ("wiki+files", "none"), ("wiki+files", "more"), ("wiki+files", "files"), ("more", "none"),
         ("lessons", "none"), ("lessons", "lessons-shuffled"), ("lessons", "wiki"), ("lessons-shuffled", "none"),
         ("kb2", "none"), ("kb2", "ask"), ("kb2", "kb2-shuffled"), ("kb2", "wiki"), ("ask", "none"), ("kb2-shuffled", "ask"),
         ("max", "full"), ("max", "none"), ("max", "ask"), ("full", "none"), ("full", "ask"))
MAIN_METRIC = "patch_f1"
SEARCH = "search only"      # the shared candidate list in its own order, no LLM
_PR_SUFFIX = re.compile(r"\s*\(#\d+\)\s*$")


def _norm_subject(message):
    return _PR_SUFFIX.sub("", (message or "").split("\n")[0]).strip().lower()


def drop_already_landed(db_path, tasks):
    """(tasks to use, dropped): a task whose change was already committed under the same subject before T (a
    backport or a cherry-pick) has its answer in the history that the KB is built from."""
    first = {}
    db = connect(db_path)
    for r in db.execute("SELECT ts, message FROM commits"):
        s = _norm_subject(r["message"])
        if len(s) >= 15:                      # "fix tests" repeats without being the same change
            first[s] = min(first.get(s, r["ts"]), r["ts"])
    messages = {t["sha"]: db.execute("SELECT message FROM commits WHERE sha=?", (t["sha"],)).fetchone()[0] for t in tasks}
    db.close()
    keep = [t for t in tasks if first.get(_norm_subject(messages[t["sha"]]), t["ts"]) >= t["ts"]]
    return keep, len(tasks) - len(keep)


def arm_score(pred, task, real):
    s = score(pred, task, real)
    return {**{m: s[m] for m in ("hit@1", "hit@3", "recall@5", "mrr")}, "patch_f1": s.get("line_f1", 0.0),
            "patched": float(bool(pred.get("patch")))}


def paired(rows, a, b, metric, seed=0, n_boot=2000):
    """Per-task difference a - b: mean, 95% bootstrap interval, and on how many tasks each side was better."""
    d = [r["scores"][a][metric] - r["scores"][b][metric] for r in rows]
    if not d:
        return None
    rng = random.Random(seed)
    boots = sorted(sum(rng.choices(d, k=len(d))) / len(d) for _ in range(n_boot))
    return {"diff": round(statistics.mean(d), 4), "ci95": [round(boots[int(0.025 * n_boot)], 4), round(boots[int(0.975 * n_boot) - 1], 4)],
            "better": sum(x > 1e-9 for x in d), "worse": sum(x < -1e-9 for x in d), "same": sum(abs(x) <= 1e-9 for x in d)}


def files_verdict(pairs) -> str:
    """Do the KB's extra candidates help? Only if they beat the short list AND an equally long one without the KB."""
    if "files vs none" not in pairs or "files vs more" not in pairs:
        return ""
    a, b = pairs["files vs none"][MAIN_METRIC], pairs["files vs more"][MAIN_METRIC]
    if a["ci95"][0] > 0 and b["ci95"][0] > 0:
        return "The KB's files help: better patches than with the short list AND than with as many extra files from the code search."
    if a["ci95"][1] < 0:
        return "The KB's files hurt: patches are worse than with the short list."
    if b["ci95"][1] < 0:
        return "The KB's files are worse than as many extra files from the code search."
    if a["ci95"][0] > 0:
        return "The KB's files beat the short list, but not an equally long list without the KB."
    return "KB files: no effect shown on patches, the 95% interval of files minus none includes 0."


def lessons_verdict(pairs) -> str:
    if "lessons vs none" not in pairs or "lessons vs lessons-shuffled" not in pairs:
        return ""
    a, b = pairs["lessons vs none"][MAIN_METRIC], pairs["lessons vs lessons-shuffled"][MAIN_METRIC]
    if a["ci95"][0] > 0 and b["ci95"][0] > 0:
        return "The lessons help: better patches than without them AND than with lessons of unrelated fixes."
    if a["ci95"][1] < 0:
        return "The lessons hurt: patches are worse than without them."
    if a["ci95"][0] > 0:
        return "Better than no lessons, but not shown to beat lessons of unrelated fixes."
    return "Lessons: no effect shown on patches, the 95% interval of lessons minus none includes 0."


def kb2_verdict(pairs) -> str:
    """KB v2 may also ask for code, so beating `none` proves nothing about the KB: it has to beat `ask`, which may ask
    too, and the placebo."""
    if "kb2 vs ask" not in pairs or "kb2 vs kb2-shuffled" not in pairs:
        return ""
    a, b = pairs["kb2 vs ask"][MAIN_METRIC], pairs["kb2 vs kb2-shuffled"][MAIN_METRIC]
    if a["ci95"][0] > 0 and b["ci95"][0] > 0:
        return "KB v2 helps: better patches than with asking for code alone AND than with unrelated past changes."
    if a["ci95"][1] < 0:
        return "KB v2 hurts: patches are worse than with asking for code alone."
    if a["ci95"][0] > 0:
        return "KB v2 beats asking for code alone, but is not shown to beat unrelated past changes."
    return "KB v2: no effect shown on patches, the 95% interval of kb2 minus ask includes 0."


def max_verdict(pairs) -> str:
    if "max vs full" not in pairs:
        return ""
    a = pairs["max vs full"][MAIN_METRIC]["ci95"]
    if a[0] > 0:
        return "The whole KB helps: better patches than with the same whole files and no KB."
    if a[1] < 0:
        return "The whole KB hurts: patches are worse than with the same whole files and no KB."
    return "The whole KB: no effect shown on patches, the 95% interval of max minus full includes 0."


# Measured on the live runs of 2026-12-25 and 27 (793 Haiku calls): what a dry run cannot know.
TOKENS_PER_EST = 1.28     # real input tokens per token of the gateway's 4-characters estimate
OUTPUT_PER_CALL = 510     # output tokens per request, thinking included


def estimate_cost(llm, patch_est_chars, ask_est=(0, 0)) -> dict | None:
    """What the requests of a dry run would cost live. Every file-picking request without an answer is followed by one
    patch request, whose size the predictor estimates. Lessons are assumed to answer as long as the other requests.
    ask_est: (calls, characters) of the second requests if Claude asked for more code on every task that allows it."""
    from .llm import PRICES, est_tokens
    price = PRICES.get(llm.model)
    if llm.mode != "dry-run" or not price:
        return None
    calls = {"lesson": llm.calls["dry_run_lesson"], "localize": llm.calls["dry_run_localize"]}
    calls["ask"] = llm.calls["dry_run_ask"]             # saved file picks, so the first patch request is known
    calls["patch"] = calls["localize"] + llm.calls["dry_run_patch"]
    calls["code asked for"] = ask_est[0]
    calls["patch_retry"] = llm.calls["dry_run_patch_retry"]     # only for saved first answers: how a new one will fail is unknown
    est = {"patch_retry": llm.usage["est_input_patch_retry"], "lesson": llm.usage["est_input_lesson"], "localize": llm.usage["est_input_localize"], "ask": llm.usage["est_input_ask"],
           "patch": est_tokens(patch_est_chars) + llm.usage["est_input_patch"], "code asked for": est_tokens(ask_est[1])}
    usd = {k: (est[k] * TOKENS_PER_EST * price[0] + calls[k] * OUTPUT_PER_CALL * price[1]) / 1e6 for k in calls}
    if llm.est_conversations_usd:
        calls["conversations"], usd["conversations"] = llm.calls["dry_run_full"], llm.est_conversations_usd
    return {"calls": calls, "usd": {k: round(v, 4) for k, v in usd.items()}, "total_usd": round(sum(usd.values()), 4)}


def verdict(pairs, n) -> str:
    main = {k: v[MAIN_METRIC] for k, v in pairs.items()}
    a, b = main.get("wiki vs none"), main.get("wiki vs shuffled")
    if not n or not a or not b:
        return "No verdict: it needs the none, wiki and shuffled arms, with an answer from Claude in all of them."
    up = lambda p: p["ci95"][0] > 0
    if up(a) and up(b):
        return "The wiki helps: better patches than without it AND than with the same amount of unrelated wiki text."
    if a["ci95"][1] < 0:
        return "The wiki hurts: patches are worse than without it."
    if up(a):
        return "Better than no wiki, but not shown to beat unrelated wiki text: the gain may only come from a longer prompt."
    return "No effect shown on patches: the 95% interval of wiki minus none includes 0 (run more tasks, or the wiki does not help yet)."


def summarize(rows, arms):
    """rows: the per-task records. Averages and pairs use only the tasks every arm answered."""
    full = [r for r in rows if all(r["answered"][a] for a in arms)]
    mean = lambda name, m: round(statistics.mean(r["scores"][name][m] for r in full), 3) if full else None
    table = {name: {m: mean(name, m) for m in METRICS + ("patched",)} for name in [SEARCH, *arms]}
    pairs = {f"{a} vs {b}": {m: paired(full, a, b, m) for m in METRICS} for a, b in PAIRS if a in arms and b in arms} if full else {}
    return {"tasks": len(rows), "tasks_answered_by_all": len(full), "main_metric": MAIN_METRIC, "arms": table, "pairs": pairs,
            "candidates_hold_a_right_file": round(statistics.mean(r["in_shortlist"] for r in rows), 3) if rows else None,
            "right_file_offered": {a: round(statistics.mean(r["offered"][a] for r in rows), 3) for a in arms} if rows else {},
            "retries": {a: dict(c) for a in arms if (c := Counter(p["retry"] for r in rows if (p := r.get("preds", {}).get(a)) and p.get("retry")))},
            "files_verdict": files_verdict(pairs), "lessons_verdict": lessons_verdict(pairs), "kb2_verdict": kb2_verdict(pairs), "max_verdict": max_verdict(pairs),
            "verdict": verdict(pairs, len(full))}


def compare_knowledge(db_path, repo, start, end, arms=KNOWLEDGE, kinds=("issue",), k=10, limit=None, llm=None, options=None,
                      title="repository", detail_days=365, on_task=None, runtime="process", image=None):
    """limit: only the latest N tasks, where the KB has the most history behind it."""
    from .sandbox.host import SandboxHost
    unknown = set(arms) - set(KNOWLEDGE)
    if unknown or not arms:
        raise ValueError(f"arms must be some of {', '.join(KNOWLEDGE)}; got {', '.join(arms) or 'none'}")
    t0 = time.perf_counter()
    mined = mine_tasks(db_path, repo, start, end, kinds)
    tasks, landed = drop_already_landed(db_path, mined)
    skipped = Counter({"change already landed before T": landed} if landed else {})
    picked = []
    for t in reversed(tasks):
        if limit and len(picked) >= limit:
            break
        snap = safe_start(repo, t)
        if snap is None:
            skipped["unsafe snapshot"] += 1
        else:
            picked.append((t, snap))
    picked.reverse()
    lessons = any(a.startswith("lessons") or a == "max" for a in arms)
    rows, usage = [], {a: Counter() for a in arms + (("writer",) if lessons else ())}
    host = SandboxHost(db_path, repo, "claude_insight", options={"measure_naive": False, **(options or {})}, llm=llm,
                       system={"title": title, "detail_days": detail_days, "write_disk": False, "lessons": lessons}, runtime=runtime,
                       **({"image": image} if image else {}))
    try:
        for t, snap in picked:
            before = _spend(llm)
            host.advance(t["T"], snapshot=True)             # with lessons on, the Writer's agent reads the new fixes here
            if lessons:
                usage["writer"].update({key: v - before[key] for key, v in _spend(llm).items()})
            if host.code.sha != snap:
                raise RuntimeError(f"sandbox code is at {host.code.sha}, expected {snap}")
            real = changed_lines(run_git(repo, "show", "--format=", "-U0", "--no-color", t["sha"]), keep=set(t["target"]))
            preds = {}
            for a in arms:
                before = _spend(llm)
                preds[a] = host.predict_change(t, k, knowledge=a)
                usage[a].update({key: v - before[key] for key, v in _spend(llm).items()})
                usage[a]["knowledge_chars"] += sum(preds[a]["info"]["knowledge_chars"])
            groups = {}                     # arms with the same source of extra files must get the same list
            for a, p in preds.items():
                groups.setdefault(KNOWLEDGE_ARMS[a][1], set()).add(tuple(p["info"]["shortlist"]))
            firsts = {tuple(p["info"]["shortlist"][:len(p["info"]["shortlist"]) - len(p["info"]["added"])]) for p in preds.values()}
            if len(firsts) != 1 or any(len(g) != 1 for g in groups.values()):
                raise RuntimeError(f"task {t['id']}: the arms did not get the same candidate files")
            shortlist = list(firsts.pop())
            row = {"task": {key: t[key] for key in ("id", "kind", "number", "sha", "ts", "subject", "title", "target")},
                   "shortlist": shortlist, "in_shortlist": float(bool(set(shortlist) & set(t["target"]))),
                   "offered": {a: float(bool(set(p["info"]["shortlist"]) & set(t["target"]))) for a, p in preds.items()},
                   "added": {a: p["info"]["added"] for a, p in preds.items() if p["info"]["added"]},
                   "suggested_by": next((p["info"]["suggested_by"] for p in preds.values() if "suggested_by" in p["info"]), None),
                   # an arm with half-written lessons would look like lessons that do not help
                   "answered": {a: bool(p["info"]["answered"]) and not ((a.startswith("lessons") or a == "max") and p["info"].get("lessons_missing"))
                                for a, p in preds.items()},
                   "scores": {SEARCH: arm_score({"files": shortlist}, t, real), **{a: arm_score(p, t, real) for a, p in preds.items()}},
                   "preds": {a: {"files": p["files"][:5], "why": p.get("why", ""), "patch": p.get("patch"),
                                 "retry": p["info"].get("retry"), "asked": p["info"].get("asked"), "turns": p["info"].get("turns"), "sections": p["info"]["sections"], "knowledge_chars": p["info"]["knowledge_chars"]}
                             for a, p in preds.items()}}
            rows.append(row)
            if on_task:
                on_task(row)
        system = host.system_stats()
        st = host.worker_stats()["predictor"]
    finally:
        host.close()
    return {"summary": summarize(rows, arms), "tasks": rows,
            "run": {"arms": list(arms), "tasks_mined": len(mined), "skipped": dict(skipped), "usage_by_arm": {a: dict(u) for a, u in usage.items()},
                    "llm": llm.report() if llm else None, "estimate": estimate_cost(llm, st.get("patch_est_chars", 0), (st.get("ask_est_calls", 0), st.get("ask_est_chars", 0))) if llm else None, "audit": host.audit_summary, "system": system,
                    "wall_seconds": round(time.perf_counter() - t0, 1)}}


def _spend(llm):
    return Counter({"tokens": llm.spent(), "cost_usd": llm.cost_usd() or 0.0, "api_calls": llm.calls["api_calls"]}) if llm else Counter()


def print_task(row, i):
    t = row["task"]
    print(f"[{i}] {day(t['ts'])}  {t['kind']} #{t['number']}: {t['title'][:70]}")
    print("     " + "  ".join(f"{a}: " + (f"{'HIT' if s['hit@1'] else 'miss'} f1 {s['patch_f1']:.2f}" if row["answered"][a] else "no answer")
                              for a, s in row["scores"].items() if a != SEARCH))


def render(res) -> str:
    s, run = res["summary"], res["run"]
    names = list(s["arms"])
    out = [f"\n== KNOWLEDGE COMPARISON ==  {s['tasks']} tasks run, {s['tasks_answered_by_all']} answered in every arm "
           f"({run['tasks_mined']} mined, skipped {run['skipped'] or 0}), {run['wall_seconds']} s"]
    if s["candidates_hold_a_right_file"] is not None:
        out.append(f"the 8 candidate files hold a right one in {s['candidates_hold_a_right_file']:.0%} of the tasks (no arm can do better on hit@1)")
    longer = {a: v for a, v in s["right_file_offered"].items() if KNOWLEDGE_ARMS[a][1]}
    if longer:
        out.append("with the extra candidates: " + ", ".join(f"{a} {v:.0%}" for a, v in longer.items()))
    if s["tasks_answered_by_all"]:
        out += ["", " " * 18 + "".join(f"{n:>18}" for n in names)]
        for m in METRICS + ("patched",):
            out.append(f"  {m:<16}" + "".join(f"{'-' if n == SEARCH and m in ('patch_f1', 'patched') else format(s['arms'][n][m], '.3f'):>18}" for n in names))
        out += ["", "  per-task difference (95% interval; tasks better / worse / same)"]
        for pair, by in s["pairs"].items():
            for m in ("hit@1", MAIN_METRIC):
                p = by[m]
                out.append(f"  {pair:<29}{m:<9} {p['diff']:+.3f}  [{p['ci95'][0]:+.3f}, {p['ci95'][1]:+.3f}]  {p['better']} / {p['worse']} / {p['same']}")
    out.append("")
    for a, u in run["usage_by_arm"].items():
        if a == "writer":
            continue
        out.append(f"  {a:<17} knowledge ~{u.get('knowledge_chars', 0) // 4 // max(1, s['tasks']):,} tokens per task, "
                   f"{u.get('api_calls', 0)} API calls, ${u.get('cost_usd', 0):.3f}")
    if s.get("retries"):
        out.append("  retried patches: " + "; ".join(f"{a} " + ", ".join(f"{n} {k}" for k, n in sorted(c.items())) for a, c in s["retries"].items()))
    for a in names:
        got = [p["asked"] for r in res["tasks"] if (p := r["preds"].get(a)) and p.get("asked") is not None]
        if any(got):
            things = [x for g in got for x in g]
            out.append(f"  {a} asked for code in {sum(map(bool, got))} of {len(got)} tasks: {len(things)} things, {sum(bool(x['found']) for x in things)} found")
    w, les = run["usage_by_arm"].get("writer"), (run.get("system") or {}).get("lessons")
    if les:
        out.append(f"  lesson agent: {les.get('requests', 0)} fixes read, {les.get('lessons', 0)} lessons kept, {les.get('nothing_to_learn', 0)} taught nothing, "
                   f"{les.get('rejected_invented_names', 0)} rejected for invented names, {les.get('unreadable', 0)} unreadable, "
                   f"{les['missing']} still missing; {(w or {}).get('api_calls', 0)} API calls, ${(w or {}).get('cost_usd', 0):.3f}")
    au = run["audit"]
    if au:
        out.append(f"  leak audit: {au['high']} HIGH, {au['warn']} warnings over {au['prompts']} prompts")
    llm = run.get("llm") or {}
    if llm.get("errors"):
        out.append(f"  {llm['calls'].get('errors', 0)} Claude call(s) FAILED, first: {llm['errors'][0]}")
    elif llm.get("mode") == "dry-run":
        out.append("  dry run: Claude was not called")
        e = run.get("estimate")
        if e:
            out.append(f"  estimated live cost: ${e['total_usd']:.2f} for {sum(e['calls'].values())} new requests ("
                       + ", ".join(f"{k} {e['calls'][k]} for ${e['usd'][k]:.2f}" for k in e["calls"] if e["calls"][k]) + "); saved answers are free")
    if llm.get("mode") == "dry-run" and not llm.get("errors") and s["tasks_answered_by_all"] < s["tasks"]:   # the missing tasks are not a random sample
        return "\n".join(out + ["", "  No verdict: a dry run leaves out every task that still needs an answer from Claude."])
    first = [f"  {s['verdict']}"] if {"wiki", "shuffled"} <= set(run["arms"]) or not (s["lessons_verdict"] or s["kb2_verdict"] or s["max_verdict"]) else []
    return "\n".join(out + [""] + first + [f"  {s[v]}" for v in ("files_verdict", "lessons_verdict", "kb2_verdict", "max_verdict") if s[v]])
