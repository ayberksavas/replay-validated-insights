"""System-level findings: problems of the system rather than of one line of code (runs in the sandbox).

Each detector reads only the state built so far (the Watcher's change log, the KnowledgeBase and the
architecture as of T) and returns findings with a stable id, the files they are about (`scope`), a
one-line claim and the commits / modules that back it. Findings are tracked across steps: new, still
open, or resolved (no longer true at a later T). The host scores them afterwards: does the scope
receive bug fixes in the following window more often than random files of the same size?

Detectors (thresholds are constructor arguments):
- fix_hotspot: a component where a large share of recent commits are bug fixes.
- hidden_coupling: two files in different components that keep changing together although neither
  imports the other.
- untested_churn: a component changed many times recently with no test file changed alongside.
- import_cycle: modules that import each other at import time.
- knowledge_silo: a busy component where almost every recent commit comes from one author.
- api_churn: a component whose public API keeps changing (removed symbols, changed signatures).
- god_module: a large module that many others import and that keeps changing.
"""
import hashlib
from collections import Counter, defaultdict

from .watcher import component

DAY = 86400
KINDS = ("fix_hotspot", "hidden_coupling", "untested_churn", "import_cycle", "knowledge_silo", "api_churn", "god_module")


def _code_files(rec):
    return [f["path"] for f in rec["files"] if f["kind"] == "code"]


class SystemicDetector:
    def __init__(self, hotspot_min_fixes=3, hotspot_ratio=0.25, coupling_min=4, coupling_conf=0.5, coupling_max_files=8,
                 churn_days=90, churn_min=5, silo_min=10, silo_share=0.8, api_days=180, api_min=3,
                 god_fan_in=5, god_loc=500, god_commits=8, year_days=365):
        self.c = dict(hotspot_min_fixes=hotspot_min_fixes, hotspot_ratio=hotspot_ratio, coupling_min=coupling_min,
                      coupling_conf=coupling_conf, coupling_max_files=coupling_max_files, churn_days=churn_days,
                      churn_min=churn_min, silo_min=silo_min, silo_share=silo_share, api_days=api_days, api_min=api_min,
                      god_fan_in=god_fan_in, god_loc=god_loc, god_commits=god_commits, year_days=year_days)
        self.findings = {}      # id -> latest version (status open | resolved)

    def run(self, kb, watcher, arch, as_of) -> dict:
        found = {}
        year = watcher.window(as_of - self.c["year_days"] * DAY)
        for f in (self._hotspots(year) + self._coupling(year, arch) + self._untested(watcher, as_of)
                  + self._cycles(arch) + self._silos(year) + self._api(watcher, as_of) + self._god(year, arch)):
            found[f["id"]] = f
        new, resolved = [], []
        for fid, f in found.items():
            old = self.findings.get(fid)
            f["first_seen"] = old["first_seen"] if old and old["status"] == "open" else as_of
            f["last_seen"], f["status"] = as_of, "open"
            if not old or old["status"] != "open":
                new.append(f)
            self.findings[fid] = f
        for fid, old in list(self.findings.items()):
            if old["status"] == "open" and fid not in found:
                self.findings[fid] = {**old, "status": "resolved", "resolved_at": as_of}
                resolved.append(self.findings[fid])
        return {"new": new, "resolved": resolved, "open": self.open()}

    def open(self) -> list[dict]:
        return sorted((f for f in self.findings.values() if f["status"] == "open"), key=lambda f: (-f["severity"], f["id"]))

    # ---- detectors ----
    def _hotspots(self, year):
        commits, fixes, files = Counter(), defaultdict(list), defaultdict(Counter)
        for r in year:
            for comp in r["components"]:
                commits[comp] += 1
                if r["is_fix"]:
                    fixes[comp].append(r["sha"])
            if r["is_fix"]:
                for p in _code_files(r):
                    files[component(p)][p] += 1
        out = []
        for comp, shas in fixes.items():
            ratio = len(shas) / commits[comp]
            if len(shas) >= self.c["hotspot_min_fixes"] and ratio >= self.c["hotspot_ratio"]:
                out.append(self._f("fix_hotspot", comp, [p for p, _ in files[comp].most_common(10)], comp,
                                   f"{len(shas)} of the last year's {commits[comp]} commits in {comp} were bug fixes ({ratio:.0%})",
                                   shas[-5:], severity=len(shas) * ratio))
        return out

    def _coupling(self, year, arch):
        n, co, ev = Counter(), Counter(), defaultdict(list)
        for r in year:
            fs = sorted(set(_code_files(r)))
            if not fs or len(fs) > self.c["coupling_max_files"]:
                continue
            for p in fs:
                n[p] += 1
            for i, a in enumerate(fs):
                for b in fs[i + 1:]:
                    co[a, b] += 1
                    ev[a, b].append(r["sha"])
        out = []
        for (a, b), k in co.items():
            if component(a) == component(b) or k < self.c["coupling_min"]:
                continue
            conf = k / min(n[a], n[b])
            if conf < self.c["coupling_conf"]:
                continue
            if arch is not None and (b in arch.edges.get(a, ()) or a in arch.edges.get(b, ())):
                continue                         # an import explains it: expected coupling
            out.append(self._f("hidden_coupling", f"{a}|{b}", [a, b], None,
                               f"{a} and {b} changed together in {k} commits ({conf:.0%} of the rarer one's changes) "
                               f"but neither imports the other", ev[a, b][-5:], severity=k * conf))
        return sorted(out, key=lambda f: -f["severity"])[:15]

    def _untested(self, watcher, as_of):
        recs = watcher.window(as_of - self.c["churn_days"] * DAY)
        touched, with_tests, files = Counter(), Counter(), defaultdict(Counter)
        for r in recs:
            has_test = r["kinds"].get("test", 0) > 0
            for comp in r["components"]:
                touched[comp] += 1
                with_tests[comp] += has_test
            for p in _code_files(r):
                files[component(p)][p] += 1
        out = []
        for comp, k in touched.items():
            if k >= self.c["churn_min"] and with_tests[comp] == 0:
                shas = [r["sha"] for r in recs if comp in r["components"]][-5:]
                out.append(self._f("untested_churn", comp, [p for p, _ in files[comp].most_common(10)], comp,
                                   f"{comp} changed in {k} commits in the last {self.c['churn_days']} days and none of them "
                                   f"changed a test", shas, severity=k / self.c["churn_min"]))
        return out

    def _cycles(self, arch):
        if arch is None:
            return []
        out = []
        for cyc in arch.cycles():
            key = hashlib.sha1("|".join(cyc).encode()).hexdigest()[:10]
            out.append(self._f("import_cycle", key, cyc, None,
                               f"{len(cyc)} modules import each other at import time: " + ", ".join("/".join(p.split("/")[-2:]) for p in cyc[:6])
                               + (" ..." if len(cyc) > 6 else ""), [], modules=cyc, severity=len(cyc)))
        return out

    def _silos(self, year):
        authors, files = defaultdict(Counter), defaultdict(Counter)
        for r in year:
            for comp in r["components"]:
                authors[comp][r["author"]] += 1
            for p in _code_files(r):
                files[component(p)][p] += 1
        out = []
        for comp, a in authors.items():
            total = sum(a.values())
            top, k = a.most_common(1)[0]
            if total >= self.c["silo_min"] and k / total >= self.c["silo_share"]:
                out.append(self._f("knowledge_silo", comp, [p for p, _ in files[comp].most_common(10)], comp,
                                   f"{k} of the last year's {total} commits in {comp} come from one author ({k / total:.0%}; "
                                   f"{len(a)} author(s) in total)", [], severity=k / total * len(files[comp]) ** 0.5))
        return out

    def _api(self, watcher, as_of):
        recs = watcher.window(as_of - self.c["api_days"] * DAY)
        changes, shas = defaultdict(list), defaultdict(list)
        for r in recs:
            for a in r["api"]:
                comp = component(a["symbol"].split("::")[0])
                changes[comp].append(a)
                shas[comp].append(r["sha"])
        out = []
        for comp, ch in changes.items():
            if len(ch) >= self.c["api_min"]:
                removed = sum(c["change"] == "removed" for c in ch)
                scope = sorted({c["symbol"].split("::")[0] for c in ch})
                out.append(self._f("api_churn", comp, scope, comp,
                                   f"the public API of {comp} changed {len(ch)} times in {self.c['api_days']} days "
                                   f"({removed} removals, {len(ch) - removed} signature changes)",
                                   list(dict.fromkeys(shas[comp]))[-5:], severity=len(ch) / self.c["api_min"]))
        return out

    def _god(self, year, arch):
        if arch is None:
            return []
        fan = arch.fan_in()
        if not fan:
            return []
        vals = sorted(v for v in fan.values() if v)
        bar = max(self.c["god_fan_in"], 3 * vals[len(vals) // 2])
        commits = Counter(p for r in year for p in _code_files(r))
        out = []
        for p, k in fan.items():
            m = arch.modules.get(p)
            if m and k >= bar and m["loc"] >= self.c["god_loc"] and commits[p] >= self.c["god_commits"]:
                out.append(self._f("god_module", p, [p], m["component"],
                                   f"{p} is imported by {k} modules, has {m['loc']} lines and changed in {commits[p]} commits "
                                   f"in the last year", [], modules=[p], severity=k * commits[p] / 100))
        return out

    @staticmethod
    def _f(kind, key, scope, comp, claim, commits, modules=(), severity=1.0):
        return {"id": f"{kind}:{key}", "kind": kind, "component": comp, "scope": list(scope), "claim": claim,
                "evidence": {"commits": list(commits), "modules": list(modules)}, "severity": round(float(severity), 3)}

    def summary(self) -> dict:
        c = Counter(f["kind"] for f in self.findings.values() if f["status"] == "open")
        return {"open": sum(c.values()), "by_kind": dict(c),
                "resolved": sum(f["status"] == "resolved" for f in self.findings.values())}
