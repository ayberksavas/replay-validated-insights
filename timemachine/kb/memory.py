"""InsightMemory: dated notes the system writes for its own future steps (per repo).

The KB (kb/base.py) is a pure function of repo events. This is the other half: conclusions the
system itself drew at an earlier T ("src/core.py: 5 of 12 commits were fixes, review changes there")
that later steps can read next to the raw history.

Rules that keep it replay-valid:
- Append-only. A note is a *version*: (id, created_at, ...). Changing a note adds a new version with a
  later created_at; nothing is edited in place, so the notebook at time T is recoverable.
- Reads are filtered by `created_at <= as_of`; a note written at T1 does not exist at T0.
- Every evidence ref (commit sha / issue number) must be visible in the KB at the note's created_at.
  Unknown or newer evidence is rejected, so a note cannot cite the future.
- Notes are written from inside the sandbox from data <= T and leave it only as plain JSON; the host
  stores them (data/<repo>/insights.jsonl). Warm start from a stored notebook is refused if it holds
  a note newer than the run's first T.
No LLM and no network here; LLM-written notes arrive through the same `add`.
"""
import json
from datetime import datetime, timezone
from .bm25 import tokenize

ACTIVE = ("active", "confirmed")          # statuses a reader sees
STATUSES = ("active", "confirmed", "refuted", "retired")
FIELDS = ("id", "created_at", "kind", "scope", "claim", "evidence", "confidence", "source", "status", "version")


class NoteError(ValueError):
    pass


def _day(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


class InsightMemory:
    def __init__(self):
        self._versions = {}       # id -> [note version, ...] in creation order
        self._pending = []        # versions added since the last drain() (the host persists these)

    # ---- writing ----
    def add(self, note: dict, as_of: int, kb=None) -> dict:
        """Add a note, or a new version of an existing one (same id). `created_at` defaults to `as_of`."""
        n = {"scope": [], "evidence": [], "confidence": 0.5, "source": "heuristic", "status": "active", **note}
        n["created_at"] = as_of if n.get("created_at") is None else n["created_at"]
        for f in ("id", "kind", "claim"):
            if not n.get(f):
                raise NoteError(f"note needs {f!r}")
        if n["status"] not in STATUSES:
            raise NoteError(f"bad status {n['status']!r}")
        if n["created_at"] > as_of:
            raise NoteError(f"note {n['id']} is dated {n['created_at']}, after T={as_of}")
        prev = self._versions.get(n["id"], [])
        if prev and n["created_at"] < prev[-1]["created_at"]:
            raise NoteError(f"note {n['id']} would go back in time")
        n["scope"], n["evidence"] = list(n["scope"]), [str(e) for e in n["evidence"]]
        if kb is not None:
            self._check_evidence(n, kb)
        n["version"] = len(prev) + 1
        n = {k: n[k] for k in FIELDS}
        self._versions.setdefault(n["id"], []).append(n)
        self._pending.append(n)
        return n

    @staticmethod
    def _check_evidence(n, kb):
        for e in n["evidence"]:
            if e.startswith("#"):
                i = kb.issues.get(int(e[1:])) if e[1:].isdigit() else None
                ts = i["ts"] if i else None
            else:
                c = kb.commit(e)
                ts = c["ts"] if c else None
            if ts is None:
                raise NoteError(f"note {n['id']} cites {e}, which is not visible in the KB")
            if ts > n["created_at"]:
                raise NoteError(f"note {n['id']} cites {e} from after its own date")

    def mark(self, note_id: str, status: str, as_of: int, reason: str = "") -> dict | None:
        """New version with another status (confirmed / refuted / retired)."""
        cur = self.latest(note_id, as_of)
        if cur is None or cur["status"] == status:
            return None
        n = {**cur, "status": status, "created_at": as_of}
        if reason:
            n["claim"] = cur["claim"] if reason in cur["claim"] else f"{cur['claim']} [{status}: {reason}]"
        return self.add(n, as_of)

    # ---- reading ----
    def latest(self, note_id: str, as_of: int) -> dict | None:
        return next((v for v in reversed(self._versions.get(note_id, ())) if v["created_at"] <= as_of), None)

    def all_latest(self, as_of: int) -> list[dict]:
        out = (self.latest(i, as_of) for i in self._versions)
        return sorted((n for n in out if n), key=lambda n: (n["created_at"], n["id"]))

    def active(self, as_of: int, kind=None) -> list[dict]:
        return [n for n in self.all_latest(as_of) if n["status"] in ACTIVE and (kind is None or n["kind"] == kind)]

    def retrieve(self, as_of: int, paths=(), text: str = "", k: int = 5, kinds=None) -> list[dict]:
        """Notes relevant to some files and/or text: path match (exact 3, same directory 1) plus word
        overlap with the claim, scaled by confidence. Only notes that exist at `as_of`."""
        paths, words = list(paths), set(tokenize(text)) if text else set()
        dirs = {p.rsplit("/", 1)[0] for p in paths if "/" in p}
        scored = []
        for n in self.active(as_of):
            if kinds and n["kind"] not in kinds:
                continue
            s = 0.0
            for sc in n["scope"]:
                s += 3.0 if sc in paths else (1.0 if "/" in sc and sc.rsplit("/", 1)[0] in dirs else 0.0)
            if words:
                s += len(words & set(tokenize(n["claim"]))) / (1 + len(words)) ** 0.5
            if s > 0:
                scored.append((s * (0.5 + n["confidence"]), n["created_at"], n["id"], n))
        scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
        return [x[3] for x in scored[:k]]

    def render(self, notes: list[dict]) -> str:
        """Compact text for a prompt: one line per note, with the date it was written."""
        return "\n".join(f"- [{_day(n['created_at'])}] {n['claim']}" for n in notes)

    def summary(self, as_of: int | None = None) -> dict:
        notes = self.all_latest(as_of if as_of is not None else 1 << 62)
        by = {}
        for n in notes:
            by[n["status"]] = by.get(n["status"], 0) + 1
        return {"notes": len(notes), "versions": sum(len(v) for v in self._versions.values()), "by_status": by}

    # ---- persistence (the host stores JSONL; the sandbox only hands notes over as plain dicts) ----
    def drain(self) -> list[dict]:
        out, self._pending = self._pending, []
        return out

    def import_notes(self, notes: list[dict], start: int):
        """Warm start from a stored notebook. Refuses notes newer than the run's first T."""
        late = [n["id"] for n in notes if n["created_at"] > start]
        if late:
            raise NoteError(f"stored notebook has {len(late)} notes after the run's start T={start}: {late[:3]}")
        for n in sorted(notes, key=lambda n: (n["created_at"], n["version"])):
            if not all(f in n for f in FIELDS):
                raise NoteError(f"stored note {n.get('id')!r} is missing fields")
            self._versions.setdefault(n["id"], []).append({k: n[k] for k in FIELDS})

    @staticmethod
    def dumps(notes: list[dict]) -> str:
        return "".join(json.dumps(n, sort_keys=True) + "\n" for n in notes)

    @staticmethod
    def loads(text: str) -> list[dict]:
        return [json.loads(l) for l in text.splitlines() if l.strip()]


# ---- deterministic notes: no LLM, derived from the KB at T ----
def hotspot_notes(kb, mem: InsightMemory, as_of: int, min_fixes=3, min_ratio=0.15, max_evidence=3) -> list[dict]:
    """Files whose history so far is full of bug fixes. One note per file; a new version only when the
    number of fixes changes, and the note is retired if the file stops qualifying."""
    out = []
    for path, s in kb._stats.items():
        nid = f"hotspot:{path}"
        cur = mem.latest(nid, as_of)
        qualifies = s["fixes"] >= min_fixes and s["fixes"] / max(1, s["commits"]) >= min_ratio
        if not qualifies:
            if cur and cur["status"] in ACTIVE:
                out.append(mem.mark(nid, "retired", as_of, "no longer a hotspot"))
            continue
        if cur and cur["status"] in ACTIVE and cur["evidence"] and _fixes_of(cur) == s["fixes"]:
            continue
        ev = sorted(s["fix_shas"], key=lambda x: (-kb.commit(x)["ts"], x))[:max_evidence]
        claim = (f"{path}: {s['fixes']} of {s['commits']} commits so far were bug fixes "
                 f"(last change {_day(s['last_ts'])}); changes here deserve extra review and tests.")
        out.append(mem.add({"id": nid, "kind": "file_hotspot", "scope": [path], "claim": claim, "evidence": ev,
                            "confidence": min(0.9, 0.4 + 0.05 * s["fixes"]), "source": "heuristic"}, as_of, kb=kb))
    return out


def _fixes_of(note) -> int:
    try:
        return int(note["claim"].split(": ", 1)[1].split(" of ", 1)[0])
    except (IndexError, ValueError):
        return -1


DERIVERS = (hotspot_notes,)


def derive_notes(kb, mem: InsightMemory, as_of: int) -> list[dict]:
    out = []
    for d in DERIVERS:
        out.extend(d(kb, mem, as_of))
    return out


# ---- the system's own predictions, and notes from the ones that turned out wrong ----
FLAG_FRAC = 0.2         # a commit counts as "flagged" if it was in the top 20% of a step's ranking (as evaluated)
OUTCOME_WINDOW = 180    # days: a flagged commit with no fix traced to it after this long is a false alarm
PRED_FIELDS = ("as_of", "task", "target", "rank", "n", "score", "flagged", "why")


class PredictionLog:
    """What the system predicted at each step (Output 1 rankings for now). Private working state: it is
    never shown to the model; notes are derived from it once an outcome is visible (outcome_notes).
    Append-only like the notebook; the host stores it next to it (<notebook>.predictions.jsonl)."""

    def __init__(self):
        self.entries, self._keys, self._pending = [], set(), []
        self._by = {}               # (task, target) -> its entries in insertion order: of() / targets() stay O(1) per target
        self.seen_fixes = set()     # fixes already traced back (SZZ) by outcome_notes
        self.blamed = {}            # introducer sha -> (fix sha, fix ts) of the earliest fix that blamed it

    def record(self, as_of: int, task: str, flags, top_frac: float = FLAG_FRAC) -> list[dict]:
        """flags: [(target, score, why)] in any order. Stores rank (1 = most risky) and whether it was flagged."""
        ranked = sorted(flags, key=lambda f: (-f[1], f[0]))
        n, n_top = len(ranked), max(1, int(len(ranked) * top_frac))
        out = []
        for i, (target, score, why) in enumerate(ranked):
            e = {"as_of": as_of, "task": task, "target": target, "rank": i + 1, "n": n, "score": round(float(score), 4),
                 "flagged": i < n_top, "why": (why or "")[:200]}
            out += self._add(e)
        return out

    def _add(self, e):
        key = (e["as_of"], e["task"], e["target"])
        if key in self._keys:       # the same step ranked twice (e.g. a resumed run): keep the first
            return []
        self._keys.add(key)
        self.entries.append(e)
        self._by.setdefault((e["task"], e["target"]), []).append(e)
        self._pending.append(e)
        return [e]

    def of(self, target, task="risky", as_of=None):
        return [e for e in self._by.get((task, target), ()) if as_of is None or e["as_of"] <= as_of]

    def targets(self, task="risky"):
        return {t for k, t in self._by if k == task}

    def drain(self) -> list[dict]:
        out, self._pending = self._pending, []
        return out

    def import_entries(self, entries: list[dict], start: int):
        late = [e["target"][:12] for e in entries if e["as_of"] > start]
        if late:
            raise NoteError(f"stored prediction log has {len(late)} predictions after the run's start T={start}: {late[:3]}")
        for e in sorted(entries, key=lambda e: (e["as_of"], e["task"], e["rank"])):
            if not all(f in e for f in PRED_FIELDS):
                raise NoteError(f"stored prediction for {e.get('target')!r} is missing fields")
            self._add({k: e[k] for k in PRED_FIELDS})
        self._pending = []          # already stored


def _subject(kb, sha, n=80):
    c = kb.commit(sha)
    s = (c["message"] or "").splitlines()[0] if c and c["message"] else ""
    return s if len(s) <= n else s[: n - 1] + "…"


def _code_files(kb, sha):
    return [f["path"] for f in kb.commit_files(sha) if not f["is_test"] and not f["is_doc"]]


def outcome_notes(kb, mem: InsightMemory, log: PredictionLog, introducers, as_of: int,
                  window_days: int = OUTCOME_WINDOW) -> list[dict]:
    """Compare earlier predictions with what is known at T and write a note for each mistake:
    model_miss         a commit ranked below the flag cut that a bug fix (<= T) was later traced back to (SZZ)
    model_false_alarm  a flagged commit with no fix traced back to it `window_days` after it was flagged
    `introducers(fix_sha)` asks the host for the SZZ blame of a released fix. Only fixes the KB knows at T
    are traced, and a fix that touches none of the predicted commits' files is skipped (no blame needed)."""
    targets = log.targets("risky")
    if not targets:
        return []
    files = {}
    for t in targets:
        for p in _code_files(kb, t):
            files.setdefault(p, set()).add(t)
    for fx in sorted(kb.fix_shas - log.seen_fixes, key=lambda s: (kb.commit(s)["ts"], s)):
        log.seen_fixes.add(fx)
        if not any(p in files for p in _code_files(kb, fx)):
            continue
        fts = kb.commit(fx)["ts"]
        for s in introducers(fx):
            if s in targets and s != fx and (s not in log.blamed or fts < log.blamed[s][1]):
                log.blamed[s] = (fx, fts)
    out = []
    for t in sorted(targets):
        preds = log.of(t, as_of=as_of)
        if not preds or not _code_files(kb, t):
            continue
        scope = _code_files(kb, t)
        where = ", ".join(scope[:3]) + (f" (+{len(scope) - 3})" if len(scope) > 3 else "")
        flagged = [e for e in preds if e["flagged"]]
        if t in log.blamed:
            fa = mem.latest(f"falsealarm:{t}", as_of)
            if fa and fa["status"] in ACTIVE:     # a fix came after all (later than the window)
                out.append(mem.mark(fa["id"], "retired", as_of, f"fix {log.blamed[t][0][:7]} traced back to it later"))
            nid = f"miss:{t}"
            if flagged or mem.latest(nid, as_of):
                continue
            e = min(preds, key=lambda e: (e["rank"], e["as_of"]))      # its best rank: still not flagged
            fx, fts = log.blamed[t]
            why = f'; my reason: "{e["why"]}"' if e["why"] else ""
            claim = (f'{where}: on {_day(e["as_of"])} I ranked commit {t[:7]} "{_subject(kb, t)}" {e["rank"]} of '
                     f'{e["n"]}, not risky{why}. Bug fix {fx[:7]} "{_subject(kb, fx)}" ({_day(fts)}) changed lines '
                     f"it wrote: I under-rated a change here.")
            out.append(mem.add({"id": nid, "kind": "model_miss", "scope": scope, "claim": claim, "evidence": [t, fx],
                                "confidence": 0.7, "source": "outcome"}, as_of, kb=kb))
        elif flagged:
            nid = f"falsealarm:{t}"
            e = flagged[0]
            if as_of - e["as_of"] < window_days * 86400 or mem.latest(nid, as_of):
                continue
            why = f'; my reason: "{e["why"]}"' if e["why"] else ""
            claim = (f'{where}: on {_day(e["as_of"])} I flagged commit {t[:7]} "{_subject(kb, t)}" as risky '
                     f'({e["rank"]} of {e["n"]}{why}). {window_days} days later no bug fix traces back to it: '
                     f"I over-rated a change here.")
            out.append(mem.add({"id": nid, "kind": "model_false_alarm", "scope": scope, "claim": claim, "evidence": [t],
                                "confidence": 0.5, "source": "outcome"}, as_of, kb=kb))
    return out
