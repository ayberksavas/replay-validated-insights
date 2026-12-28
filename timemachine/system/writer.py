"""Writer: keeps the knowledge base as a cross-referenced Markdown wiki and checks it (runs in the sandbox).

Pages (under <sandbox>/wiki, also handed to the host on request):
- index.md: overview, components, open findings, latest changes, the latest self-check.
- components/<name>.md: modules, public symbols, imports in / out, tests, history, findings, recent changes.
- changes/<YYYY-MM>.md: the Watcher's change record of every commit in that month (one anchor per commit).
- bugs.md: known bug fixes by component and the files with most fixes.
- issues/<from>-<to>.md: issues that commits refer to, with the commits that mention them.
- lessons/<YYYY-MM>.md: what each bug fix taught (lessons.py, the only part an LLM writes; only when switched on).
- findings.md: open and resolved systemic findings with their evidence.
Every reference is a relative link with an explicit anchor, so pages point at each other and at the
change record behind each claim.

Only pages whose inputs changed are re-rendered; a page is rewritten on disk only when its text
changed. After writing, the Writer checks its own output before the step ends:
- every link points at a page and an anchor that exist,
- every commit / issue it cites is visible at T (nothing from the future, nothing invented),
- a sample of the import edges it claims is re-checked against the source text.
The result is part of the step's output and of index.md; a failing check is an error, not a warning.
"""
import hashlib
import os
import posixpath
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone

from .watcher import Watcher, component

DAY = 86400
LINK_RE = re.compile(r"\]\(([^)#\s]*)(?:#([^)\s]+))?\)")
ANCHOR_RE = re.compile(r'<a id="([^"]+)"></a>')


def day(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


def month(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m")


def slug(comp):
    return "_root" if comp == "(root)" else re.sub(r"[^\w.-]+", "__", comp)


def fanchor(fid):
    return "f-" + hashlib.sha1(fid.encode()).hexdigest()[:10]


def esc(s):
    return (s or "").replace("|", "\\|").replace("\n", " ").replace("<", "&lt;")

def top(counts, n):
    """Counter.most_common with ties in name order: the counts are built from sets, so their own order changes per run."""
    return sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:n]


class Writer:
    def __init__(self, root=None, title="repository", recent=15, sample_edges=30, issues_per_page=500):
        self.dir = os.path.join(root, "wiki") if root else None
        self.title, self.recent, self.sample_edges, self.issues_per_page = title, recent, sample_edges, issues_per_page
        self.pages = {}                 # page path -> text
        self.dirty = set()              # pages changed since the host last collected them
        self.dirty_disk = set()         # pages changed since they were last written to <sandbox>/wiki
        self._step_pages = set()        # pages whose text changed in the latest step
        self._slug_comp = {}            # component page -> component name
        self.cites = defaultdict(lambda: {"commits": set(), "issues": set()})
        self.steps = 0
        self.last_check = None
        self.stats = Counter()

    # ---- links ----
    def _link(self, src, dst, anchor=None, text=None):
        rel = posixpath.relpath(dst, posixpath.dirname(src) or ".")
        return f"[{text or dst}]({rel}{'#' + anchor if anchor else ''})"

    def _commit(self, page, rec):
        self.cites[page]["commits"].add(rec["sha"])
        return self._link(page, f"changes/{month(rec['ts'])}.md", "c-" + rec["sha"][:10], f"`{rec['sha'][:7]}`")

    def _issue(self, page, n):
        self.cites[page]["issues"].add(n)
        return self._link(page, self._issue_bucket(n), f"i-{n}", f"#{n}")

    def _comp(self, page, comp):
        return self._link(page, f"components/{slug(comp)}.md", text=f"`{comp}`")

    # ---- one step ----
    def update(self, kb, watcher: Watcher, arch, detector, memory, as_of, new_records, delta, lessons=None) -> dict:
        self.steps += 1
        self._step_pages = set()
        self._watcher, self._kb, self._arch, self._det, self._mem, self.as_of = watcher, kb, arch, detector, memory, as_of
        comps_now = self._components()
        touched = {c for r in new_records for c in r["components"]}
        for f in delta["new"] + delta["resolved"]:      # pages that list a finding must follow it
            touched |= ({f["component"]} if f.get("component") else set()) | {component(p) for p in f["scope"]}
        if arch is not None and (arch.code.last_changed or arch.code.last_removed):
            touched |= {component(p) for p in arch.code.last_changed | arch.code.last_removed}
        first = not self.pages
        self._lessons = lessons or {}
        months = {month(r["ts"]) for r in new_records}
        if first:
            months |= {month(watcher.records[s]["ts"]) for s in watcher.order}
        # late facts (a commit re-classified as a fix) show up on the latest pages
        months |= {month(as_of)}
        for m in sorted(months):
            self._put(f"changes/{m}.md", self._changes_page(m))
        for comp in sorted(comps_now if first else (touched & set(comps_now)) | {c for c in touched if c not in comps_now}):
            self._put(f"components/{slug(comp)}.md", self._component_page(comp))
        self._put("bugs.md", self._bugs_page())
        for m in sorted({month(l["ts"]) for l in self._lessons.values()}):
            self._put(f"lessons/{m}.md", self._lessons_page(m))
        for p, text in self._issues_pages().items():
            self._put(p, text)
        self._put("findings.md", self._findings_page())
        self._put("index.md", self._index_page(comps_now, check=self.last_check))
        check = self.check()
        if not check["ok"]:
            # the Writer does not release a wiki that fails its own check: re-render the pages at fault
            # (from the current state) and check again; what was repaired is part of the step's output
            first_errors = {k: len(check[k]) for k in ("broken_links", "not_visible", "edge_failures")}
            repaired = self._repair(check["pages_with_errors"])
            check = self.check()
            check["repaired_pages"], check["errors_before_repair"] = repaired, first_errors
            self.stats["repairs"] += len(repaired)
        self.last_check = check
        self._put("index.md", self._index_page(comps_now, check=check))   # the index shows this step's check
        if self.dir:      # mirror to <sandbox>/wiki (inside the jail; in docker the tmpfs work dir)
            for p in sorted(self.dirty_disk):
                path = os.path.join(self.dir, *p.split("/"))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(self.pages[p])
            self.dirty_disk = set()
        return {"pages": len(self.pages), "pages_rewritten": len(self._step_pages), "check": check}

    def _put(self, page, text):
        if self.pages.get(page) == text:
            return
        self._step_pages.add(page)
        self.pages[page] = text
        self.dirty.add(page)
        self.dirty_disk.add(page)
        self.stats["page_writes"] += 1

    def collect(self) -> dict:
        """Pages changed since the last collect (the host mirrors them; works for both sandbox runtimes)."""
        out = {p: self.pages[p] for p in sorted(self.dirty)}
        self.dirty = set()
        return out

    # ---- data helpers ----
    def _components(self):
        comps = set(self._watcher.by_component)
        if self._arch is not None:
            comps |= {self._arch.modules[p]["component"] for p in self._arch.sources()}
        return sorted(comps)

    def _year(self):
        return self._watcher.window(self.as_of - 365 * DAY)

    # ---- pages ----
    def _changes_page(self, m):
        page = f"changes/{m}.md"
        self.cites[page] = {"commits": set(), "issues": set()}
        recs = [self._watcher.records[s] for s in self._watcher.order if month(self._watcher.records[s]["ts"]) == m]
        out = [f"# Changes in {m}", "", self._link(page, "index.md", text="index") + f" · {len(recs)} commit(s)", ""]
        for r in sorted(recs, key=lambda r: (r["ts"], r["sha"])):
            self.cites[page]["commits"].add(r["sha"])
            out.append(f'<a id="c-{r["sha"][:10]}"></a>')
            out.append(f"### {day(r['ts'])} · `{r['sha'][:7]}` · {esc(r['subject'])}")
            meta = [f"author: {esc(r['author'])}", "bug fix: yes" if r["is_fix"] else "bug fix: no", f"detail: {r['detail']}"]
            if r["refs"]:
                meta.append("refs: " + ", ".join(self._issue(page, n) if n in self._kb.issues else f"#{n}" for n in r["refs"][:8]))
            out.append("- " + " · ".join(meta))
            if r["components"]:
                out.append("- components: " + ", ".join(self._comp(page, c) for c in r["components"][:10]))
            out.append("- files: " + ", ".join(f"{v} {k}" for k, v in sorted(r["kinds"].items())))
            code = [f["path"] for f in r["files"] if f["kind"] == "code"]
            if code:
                out.append("- code changed: " + ", ".join(f"`{p}`" for p in code[:6]) + (f" and {len(code) - 6} more" if len(code) > 6 else ""))
            s = r["symbols"]
            for label, key in (("added", "added"), ("removed", "removed"), ("modified", "modified")):
                if s[key]:
                    out.append(f"- {label}: " + ", ".join(f"`{x.split('::')[1]}` ({x.split('::')[0].rsplit('/', 1)[-1]})" for x in s[key][:12]))
            for a in r["api"][:6]:
                out.append(f"- API {a['change']}: `{esc(a['symbol'])}`" + (f" → `{esc(a.get('new', ''))[:100]}`" if a.get("new") else ""))
            if r["deps"]["added"] or r["deps"]["removed"]:
                out.append("- dependencies: " + ", ".join([f"+`{d}`" for d in r["deps"]["added"][:6]] + [f"-`{d}`" for d in r["deps"]["removed"][:6]]))
            out.append("")
        return "\n".join(out)

    def _repair(self, pages):
        done = []
        for page in sorted(pages):
            if page.startswith("components/"):
                comp = self._slug_comp.get(page)
                if comp is not None:
                    self._put(page, self._component_page(comp))
                    done.append(page)
            elif page.startswith("changes/"):
                self._put(page, self._changes_page(page[len("changes/"):-3]))
                done.append(page)
            elif page.startswith("lessons/"):
                self._put(page, self._lessons_page(page[len("lessons/"):-3]))
                done.append(page)
            elif page.startswith("issues/"):
                for p, text in self._issues_pages(only={page}).items():
                    self._put(p, text)
                done.append(page)
            elif page in ("bugs.md", "findings.md"):
                self._put(page, {"bugs.md": self._bugs_page, "findings.md": self._findings_page}[page]())
                done.append(page)
        return done

    def _component_page(self, comp):
        page = f"components/{slug(comp)}.md"
        self._slug_comp[page] = comp
        self.cites[page] = {"commits": set(), "issues": set()}
        arch, w = self._arch, self._watcher
        out = [f"# Component `{comp}`", "", self._link(page, "index.md", text="index") + f" · as of {day(self.as_of)}", ""]
        if arch is not None:
            mods = sorted(p for p in arch.sources() if arch.modules[p]["component"] == comp)
            fan = arch.fan_in()
            if mods:
                out += ["## Modules", "", "| module | lines | public symbols | imported by | tests importing it |", "|---|---|---|---|---|"]
                for p in mods[:60]:
                    m = arch.modules[p]
                    syms = ", ".join(f"`{x}`" for x in m["public"][:8]) + (" …" if len(m["public"]) > 8 else "")
                    out.append(f"| `{p}` | {m['loc']} | {syms or '-'} | {fan.get(p, 0)} | {len(arch.tested_by.get(p, ()))} |")
                out.append("")
            info = arch.components().get(comp)
            if info and (info["depends_on"] or info["used_by"]):
                out.append("## Dependencies")
                out.append("")
                if info["depends_on"]:
                    out.append("- depends on: " + ", ".join(f"{self._comp(page, c)} ({k})" for c, k in top(info["depends_on"], 12)))
                if info["used_by"]:
                    out.append("- used by: " + ", ".join(f"{self._comp(page, c)} ({k})" for c, k in top(info["used_by"], 12)))
                out.append("")
        year = [r for r in self._year() if comp in r["components"]]
        authors = Counter(r["author"] for r in year)
        fixes = [r for r in year if r["is_fix"]]
        api = sum(len(r["api"]) for r in year)
        out += ["## Last year", "",
                f"- commits: {len(year)} · bug fixes: {len(fixes)} · public API changes: {api} · authors: {len(authors)}"]
        if authors:
            out.append("- main authors: " + ", ".join(f"{esc(a)} ({k / len(year):.0%})" for a, k in authors.most_common(3)))
        out.append("")
        open_f = [f for f in self._det.open() if f.get("component") == comp or any(component(p) == comp for p in f["scope"])]
        if open_f:
            out += ["## Open findings", ""]
            out += [f"- {self._link(page, 'findings.md', fanchor(f['id']), f['kind'])}: {esc(f['claim'])}" for f in open_f[:10]]
            out.append("")
        if self._mem is not None:
            notes = self._mem.retrieve(self.as_of, paths=[p for r in year for p in (f["path"] for f in r["files"])][:50], k=5)
            notes = [n for n in notes if any(component(p) == comp for p in n.get("scope") or [])]
            if notes:
                out += ["## Notes from earlier steps", ""] + [f"- {day(n['created_at'])}: {esc(n['claim'])}" for n in notes] + [""]
        recs = [w.records[s] for s in w.by_component.get(comp, [])[-self.recent:]][::-1]
        if recs:
            out += ["## Recent changes", ""]
            out += [f"- {day(r['ts'])} {self._commit(page, r)} {esc(r['subject'][:90])}: {esc(Watcher.describe(r))}" for r in recs]
            out.append("")
        if fixes:
            out += ["## Recent bug fixes", ""] + [f"- {day(r['ts'])} {self._commit(page, r)} {esc(r['subject'][:100])}" for r in fixes[-10:][::-1]] + [""]
        return "\n".join(out)

    def _bugs_page(self):
        page = "bugs.md"
        self.cites[page] = {"commits": set(), "issues": set()}
        w = self._watcher
        by = defaultdict(list)
        for s in w.order:
            r = w.records[s]
            if r["is_fix"]:
                for c in r["components"] or ["(no code)"]:
                    by[c].append(r)
        out = ["# Known bug fixes", "", self._link(page, "index.md", text="index") + f" · as of {day(self.as_of)} · "
               f"{len(self._kb.fix_shas)} fix commit(s) visible", ""]
        files = sorted(((p, s["fixes"], s["commits"]) for p, s in self._kb._stats.items() if s["fixes"]), key=lambda x: (-x[1], x[0]))[:15]
        if files:
            out += ["## Files with most fixes", "", "| file | fixes | commits |", "|---|---|---|"]
            out += [f"| `{p}` | {f} | {c} |" for p, f, c in files] + [""]
        for c in sorted(by, key=lambda c: -len(by[c])):
            name = self._comp(page, c) if c != "(no code)" else c
            out += [f"## {name} ({len(by[c])})", ""]
            out += [f"- {day(r['ts'])} {self._commit(page, r)} {esc(r['subject'][:100])}" for r in by[c][-20:][::-1]]
            out.append("")
        return "\n".join(out)

    def _issue_bucket(self, n):
        lo = n // self.issues_per_page * self.issues_per_page
        return f"issues/{lo}-{lo + self.issues_per_page - 1}.md"

    def _lessons_page(self, m):
        page = f"lessons/{m}.md"
        self.cites[page] = {"commits": set(), "issues": set()}
        here = sorted((l for l in self._lessons.values() if month(l["ts"]) == m), key=lambda l: (l["ts"], l["sha"]))
        out = [f"# Lessons from bug fixes in {m}", "", self._link(page, "index.md", text="index") + f" · {len(here)} lesson(s), written by an LLM", ""]
        for l in here:
            linked = [self._issue(page, n) if n in self._kb.issue_commits and n in self._kb.issues else f"#{n}" for n in l["numbers"]]
            out += [f'<a id="l-{l["sha"][:10]}"></a>',
                    f"### {day(l['ts'])} · {self._commit(page, self._watcher.records[l['sha']])} · {esc(l['title'])}"
                    + (f" ({', '.join(linked)})" if linked else ""),
                    "- files: " + ", ".join(f"`{p}`" for p in l["files"][:6]),
                    f"- root cause: {esc(l['root_cause'])}", f"- rule: {esc(l['rule'])}",
                    f"- how it was fixed: {esc(l['fix_pattern'])}", f"- remember when: {esc(l['applies_when'])}", ""]
        return "\n".join(out)

    def _issues_pages(self, only=None):
        """Issues that commits refer to, in pages of `issues_per_page` numbers. Returns {page: text}."""
        kb, w = self._kb, self._watcher
        nums = sorted(n for n in kb.issue_commits if n in kb.issues)
        buckets = defaultdict(list)
        for n in nums:
            buckets[self._issue_bucket(n)].append(n)
        out = {}
        for page, ns in buckets.items():
            if only is not None and page not in only:
                continue
            self.cites[page] = {"commits": set(), "issues": set()}
            lines = [f"# Issues {page[7:-3]} referenced by commits", "", self._link(page, "index.md", text="index") + f" · {len(ns)} issue(s)", ""]
            for n in ns:
                i = kb.issues[n]
                self.cites[page]["issues"].add(n)
                labels = ", ".join(kb.labels(n))
                lines.append(f'<a id="i-{n}"></a>')
                lines.append(f"- **#{n}** {'PR' if i['is_pr'] else 'issue'} · {kb.issue_state.get(n, 'open')}"
                             + (f" · {esc(labels)}" if labels else "") + f" · {esc(i['title'][:120])}")
                shas = sorted((s for s in kb.issue_commits[n] if s in w.records), key=lambda s: w.records[s]["ts"])[:8]
                if shas:
                    lines.append("  - commits: " + ", ".join(self._commit(page, w.records[s]) for s in shas))
            lines.append("")
            out[page] = "\n".join(lines)
        return out

    def _findings_page(self):
        page = "findings.md"
        self.cites[page] = {"commits": set(), "issues": set()}
        w = self._watcher
        open_f = self._det.open()
        out = ["# Systemic findings", "", self._link(page, "index.md", text="index") + f" · {len(open_f)} open", ""]
        for kind in sorted({f["kind"] for f in open_f}):
            out += [f"## {kind}", ""]
            for f in [x for x in open_f if x["kind"] == kind]:
                out.append(f'<a id="{fanchor(f["id"])}"></a>')
                out.append(f"- **{esc(f['claim'])}** (since {day(f['first_seen'])})")
                comps = sorted({component(p) for p in f["scope"]})
                out.append("  - scope: " + ", ".join(f"`{p}`" for p in f["scope"][:8]) + (" …" if len(f["scope"]) > 8 else "")
                           + " · in " + ", ".join(self._comp(page, c) for c in comps[:5]))
                ev = [w.records[s] for s in f["evidence"]["commits"] if s in w.records]
                if ev:
                    out.append("  - evidence: " + ", ".join(self._commit(page, r) for r in ev))
            out.append("")
        resolved = sorted((f for f in self._det.findings.values() if f["status"] == "resolved"), key=lambda f: -f["resolved_at"])[:30]
        if resolved:
            out += ["## Resolved", ""]
            out += [f"- {f['kind']}: {esc(f['claim'])} (open {day(f['first_seen'])} – {day(f['resolved_at'])})" for f in resolved]
            out.append("")
        return "\n".join(out)

    def _index_page(self, comps, check):
        page = "index.md"
        self.cites[page] = {"commits": set(), "issues": set()}
        kb, w, arch = self._kb, self._watcher, self._arch
        year = self._year()
        per = defaultdict(lambda: [0, 0])
        for r in year:
            for c in r["components"]:
                per[c][0] += 1
                per[c][1] += r["is_fix"]
        ci = arch.components() if arch is not None else {}
        s = kb.summary()
        out = [f"# Knowledge base: {esc(self.title)}", "",
               f"As of **{day(self.as_of)}** (step {self.steps}). Written from data visible at that time only.", "",
               "## Overview", "", "| commits | issues | PRs | known fixes | components | modules | open findings |", "|---|---|---|---|---|---|---|",
               f"| {s['commits']} | {s['issues']} | {s['prs']} | {s['fixes']} | {len(comps)} | "
               f"{len(arch.sources()) if arch is not None else '-'} | {len(self._det.open())} |", "",
               "Pages: " + " · ".join(self._link(page, p, text=t) for p, t in
                                       (("findings.md", "findings"), ("bugs.md", "bug fixes"),
                                        (f"changes/{month(self.as_of)}.md", "this month's changes"),
                                        *([(max(p for p in self.pages if p.startswith("lessons/")), "latest lessons")] if self._lessons else []))), "",
               "## Components", "", "| component | modules | lines | commits (1y) | fixes (1y) | depends on |", "|---|---|---|---|---|---|"]
        for c in sorted(comps, key=lambda c: (-per[c][0], c))[:80]:
            info = ci.get(c, {})
            deps = ", ".join(x for x, _ in top(info.get("depends_on", Counter()), 3)) if info else ""
            out.append(f"| {self._comp(page, c)} | {len(info.get('files', [])) if info else '-'} | {info.get('loc', '-') if info else '-'} | "
                       f"{per[c][0]} | {per[c][1]} | {esc(deps)} |")
        out.append("")
        open_f = self._det.open()
        if open_f:
            out += ["## Open systemic findings", ""]
            out += [f"- {self._link(page, 'findings.md', fanchor(f['id']), f['kind'])}: {esc(f['claim'])}" for f in open_f[:12]]
            out.append("")
        recent = w.recent(10)
        if recent:
            out += ["## Latest changes", ""] + [f"- {day(r['ts'])} {self._commit(page, r)} {esc(r['subject'][:90])}" for r in recent] + [""]
        if check:
            ok = "passed" if check["ok"] else "FAILED"
            out += ["## Self-check", "",
                    f"{ok}: {check['links']} links ({len(check['broken_links'])} broken), {check['cited']} citations "
                    f"({len(check['not_visible'])} not visible at T), {check['edges_checked']} import claims re-read from the code "
                    f"({len(check['edge_failures'])} not confirmed).", ""]
        return "\n".join(out)

    # ---- self-check ----
    def check(self) -> dict:
        anchors = {p: set(ANCHOR_RE.findall(t)) for p, t in self.pages.items()}
        broken, n_links, at_fault = [], 0, set()
        for p, text in self.pages.items():
            for target, anchor in LINK_RE.findall(text):
                n_links += 1
                dst = posixpath.normpath(posixpath.join(posixpath.dirname(p), target)) if target else p
                if dst not in self.pages or (anchor and anchor not in anchors[dst]):
                    broken.append(f"{p} -> {target}#{anchor}")
                    at_fault.add(p)
        not_visible, cited = [], 0
        for p, c in self.cites.items():
            for sha in c["commits"]:
                cited += 1
                rec = self._kb.commit(sha)
                if rec is None or rec["ts"] > self.as_of:
                    not_visible.append(f"{p}: commit {sha[:10]}")
                    at_fault.add(p)
            for n in c["issues"]:
                cited += 1
                i = self._kb.issues.get(n)
                if i is None or i["ts"] > self.as_of:
                    not_visible.append(f"{p}: issue #{n}")
                    at_fault.add(p)
        edge_fail, checked = [], 0
        if self._arch is not None:
            edges = sorted((a, b) for a, bs in self._arch.edges.items() for b in bs)
            step = max(1, len(edges) // self.sample_edges)
            for a, b in edges[::step][: self.sample_edges]:
                checked += 1
                if not self._arch.imports_text_mentions(a, b):
                    edge_fail.append(f"{a} -> {b}")
        self.stats["checks"] += 1
        return {"ok": not broken and not not_visible and not edge_fail, "links": n_links, "broken_links": broken[:20],
                "cited": cited, "not_visible": not_visible[:20], "edges_checked": checked, "edge_failures": edge_fail[:20],
                "pages_with_errors": sorted(at_fault)}
