"""ClaudeInsight: knowledge-base-grounded Claude review, built to spend few tokens.

Runs inside the sandbox. It never sees an API key and has no network: requests go to the host's LLM
gateway through view.llm(), which caches responses, meters tokens and enforces a budget. With no
LLM available (dry run, budget spent, error) every method falls back to the KB heuristic, so the
predictor always returns a full ranking.

Token levers (each one is counted in `stats`):
1. Prefilter: the KB heuristic picks the top `prefilter` share of candidates (bounded by
   min_llm/max_llm); docs-only commits are never sent. Claude only re-ranks a short list.
2. Batching: ONE request per time step covers Output 1 (risk) and Output 2 (needs tests).
3. Compact packets: short ids (c1, c2) instead of 40-char SHAs, file history as numbers from the
   KB, diffs cut to changed code lines (no context lines, no test/doc files), capped per file and
   per commit.
4. Prompt caching: the long instructions are a fixed system prompt (cache_control on the host);
   only the per-step packets vary.
5. Issue search: BM25 retrieves; Claude reranks only when BM25 is ambiguous (top hit not clearly
   ahead), from titles and short excerpts.
6. The host caches responses by request hash: re-running a replay costs zero tokens.
"""
import difflib
import json
import math
import re
import zlib
from collections import Counter

from .fullcontext import CODE_CHARS, FullContext
from .heuristics import KBHeuristic, KBHistory
from .kb.code import DEF_RE
from .kb.facts import index_facts, own_numbers
from .kb.lookup import find
from .kb.precedents import Precedents, related_code
from .kb.suggest import FileSuggester
from .predictor import Flag, task_text

COMMIT_SYSTEM = """You are a senior reviewer inside a software-quality assistant. You see commits that \
landed in an open-source repository during the last few weeks, as compact evidence packets built from \
the repository's own history. You see nothing that happened after these commits, so judge from the \
evidence only.

For every packet return:
- risk (integer 0-100): how likely it is that this commit introduced a defect that a later bug-fix \
commit will have to repair (the fix would change lines this commit wrote).
- needs_tests (integer 0-100): how likely it is that this commit changed behaviour without adequate \
tests, so that tests for this code get added later or a later bug fix touches it.
- why: at most 12 words naming the main reason. No preamble.

Packet format:
  <id> | <commit subject>
  author: <n> earlier commits in this repo
  files: <code path> +<added>/-<deleted> hist=<commits touching it>c/<earlier bug fixes on it>f  (one per line)
  tests touched: yes|no
  diff: changed code lines only, '+' added, '-' removed, '@@' gives the enclosing function; test and \
documentation files and unchanged context lines are left out; long diffs are cut.

What usually raises risk:
- new or rewritten logic (conditions, parsing, error handling, defaults, encodings, concurrency, \
platform-specific paths), especially in files with several earlier bug fixes;
- large or scattered changes across many code files; changes to public APIs or behaviour others rely on;
- a fix that only treats a symptom, or touches code that was fixed repeatedly before;
- authors with few earlier commits in this repository.
What usually lowers risk:
- typo, formatting, typing-only, comments, version bumps, dependency pins, renames with no logic change;
- small, local changes that come with tests;
- reverts of a recent change (they restore known-good code).
For needs_tests, behaviour changes without 'tests touched: yes' score high; pure refactors, \
documentation and build/CI changes score low.

Calibrate across the batch: typically only about one commit in five is later traced to a bug. Use \
the whole 0-100 range and make the scores rank the packets; do not give everything a middle value. \
Return exactly one entry per packet id, using the ids as given."""

EVIDENCE_SYSTEM = """

Packets also carry history from this repository, all from before your review:
- functions changed: each function the commit changed, with how many earlier commits / bug fixes touched that same \
function in the last two years (`12c/4f`). A function that keeps being fixed is fragile.
- earlier fix in <function>: a bug fix in the same function, before or after this commit, with the lines it \
changed. Read it as precedent: does this commit write the same kind of logic that had to be fixed there before, \
or undo what a fix did?
- bugs traced to these functions before: how many past bugs (fixes traced back to the commit that caused them) \
lived in each changed function, and their types.
- similar past bug b<n>: a past bug of this repository whose buggy and fixed lines look most like this diff: what \
was written (bug: -), how it was fixed (fix: +), the fix's subject and issue. Does this commit make the same \
mistake again, or does it touch code where that kind of mistake happens?
- already traced: a bug fix released after this commit changed lines it wrote, so at least one bug from it is \
known. Follow-up fixes to the same change are common.
- usually changed together, not in this commit: files that changed together with these files most of the time \
(k of n changes) but were left out, often the matching test or a sibling module. An incomplete change is a classic \
source of bugs and of missing tests.
- PR / reviewers said / addresses issue: the pull request's description, review comments written before the \
merge, and the issues it closes with their labels and the start of their text. Does the code do what the issue \
asks? Did a reviewer raise a concern that the code does not answer?
- the diff shows each changed function whole: unchanged lines start with a space. Check the changed lines against \
the rest of the function: conditions, early returns, None and empty cases, types, units, off-by-one.
A later bug fix is traced back to this commit when it changes lines this commit wrote. Weigh how much new or \
rewritten logic the commit adds together with how likely that logic is wrong, judged from the code and the \
history above."""

KINDS = ["feature", "bugfix", "refactor", "mechanical", "tests_docs", "build_ci", "revert"]
AREAS = ["error_handling", "parsing", "concurrency", "platform", "api_contract", "data_model", "defaults_config",
         "performance", "security"]

STRUCTURED_SYSTEM = """

Answer with these fields for every packet (they replace risk):
- defect (integer 0-100): how likely this commit introduced a defect that a later bug-fix commit will repair (the \
fix would change lines this commit wrote). Same meaning and calibration as risk above.
- needs_tests (integer 0-100): as above.
- kind: feature, bugfix, refactor, mechanical (renames, moves, formatting, version bumps, generated code), \
tests_docs, build_ci or revert.
- areas: the risky areas the changed logic touches, zero to three of: error_handling, parsing, concurrency, \
platform, api_contract, data_model, defaults_config, performance, security.
- incomplete: true when callers, tests, docs or sibling code that should change together with it were left \
inconsistent.
- resembles: the id of a similar past bug in the packet (like b12) that this change repeats, or "" if none does.
- why: at most 12 words naming the main reason."""

COMMIT_SCHEMA_V2 = {
    "type": "object",
    "properties": {"commits": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "defect": {"type": "integer"}, "needs_tests": {"type": "integer"},
                       "kind": {"type": "string", "enum": KINDS},
                       "areas": {"type": "array", "items": {"type": "string", "enum": AREAS}},
                       "incomplete": {"type": "boolean"}, "resembles": {"type": "string"}, "why": {"type": "string"}},
        "required": ["id", "defect", "needs_tests", "kind", "areas", "incomplete", "resembles", "why"],
        "additionalProperties": False}}},
    "required": ["commits"], "additionalProperties": False,
}

FULL_DIFF_SYSTEM = """

In this run the diff in a packet is the FULL diff of the commit instead of changed code lines only: it \
includes context lines and test and documentation files. A very long diff is cut and says so."""

BUG_PAIRS_SYSTEM = """

Some packets end with EARLIER BUGS IN THESE FILES: pairs from this repository's past, each an earlier \
commit that introduced a defect and the later commit that fixed it (traced by blaming the lines the fix \
changed, so a pairing can be wrong). Use them to see how things have broken here before and whether this \
commit repeats the pattern or touches the same logic. A file having had bugs is not by itself a reason \
to score high. A pair marked (THIS COMMIT) means a fix for the packet's own commit has already landed."""

MEMORY_SYSTEM = """

Some packets or requests carry NOTES FROM EARLIER STEPS: short, dated notes this assistant wrote about \
this repository at earlier points in its history. Two kinds: facts about the history (for example files \
that kept needing bug fixes), and checks of its own earlier judgements against what happened later (a \
change it ranked as safe that a later bug fix was traced back to, or one it flagged that never needed a \
fix). Read the second kind as hints about where your judgement has been off for this repository. Notes \
are not facts about the packet in front of you: they can be outdated, and the evidence in the packet wins \
when they disagree. Use a note only when the packet touches what it names."""

# What change prediction may read besides the task and the code (`change_kb`, or per task: task["knowledge"]):
#   none      nothing: the control
#   index     facts from the KnowledgeBase index (file history, similar past issues)
#   wiki      the sections of the Writer's wiki that match the task
#   shuffled  placebo: unrelated wiki sections of the same kinds and lengths
# In all four the candidate files come from a search of the code alone, so the arms differ only in the prompt.
# arm -> (knowledge text in the prompt, where extra candidate files come from)
KNOWLEDGE_ARMS = {
    "none": ("none", None), "index": ("index", None), "wiki": ("wiki", None), "shuffled": ("shuffled", None),
    "more": ("none", "code"),            # the code search's own next files: is a longer list enough?
    "files": ("none", "kb"),             # files the knowledge base suggests (kb/suggest.py)
    "wiki+files": ("wiki", "kb"),
    "lessons": ("lessons", None),        # what past bug fixes taught, written by an LLM (system/lessons.py)
    "lessons-shuffled": ("lessons-shuffled", None),      # placebo: lessons of unrelated fixes
    "ask": ("none", None),               # no KB, but Claude may ask once for code it was not shown
    "kb2": ("kb2", None),                # KB v2 (kb/precedents.py): the code of similar past changes; may ask as well
    "kb2-shuffled": ("kb2-shuffled", None),              # placebo: unrelated past changes, same form; may ask as well
    "full": ("full", None),              # no savings (fullcontext.py): whole files, any number of requests, no KB
    "max": ("max", None),                # the same, and everything the KB has
}
ASK_ARMS = ("ask", "kb2", "kb2-shuffled")
ASK_ITEMS, ASK_CHARS = 4, 12_000         # most things one request may name, and most characters of the answer
KNOWLEDGE = tuple(KNOWLEDGE_ARMS)
LESSON_CHARS = 2000      # a lesson is one argument (cause, rule, fix, when): never cut one of its parts away

KNOWLEDGE_SYSTEM = """

The request also carries PROJECT KNOWLEDGE: excerpts from a knowledge base about this repository, built \
automatically from its history up to now (earlier changes, bug fixes, issues, structure). The excerpts were \
picked by a search, so some or all of them may have nothing to do with the task. Use what bears on the task \
and ignore the rest; when an excerpt disagrees with the task or the code, the task and the code win."""

KNOWLEDGE_V2_SYSTEM = """

The request also carries PROJECT KNOWLEDGE, collected automatically from this repository's history up to now: past \
changes that resemble the task (when it was, what it was for, and part of its real diff) and who uses the code in \
question. Use a past change as an example of how this project solves such things: which function it changes, which \
helpers it uses, which conventions it follows. The code may have moved on since, so copy "find" text only from the \
files shown, never from a past change. A past change that has nothing to do with the task is to be ignored; when it \
disagrees with the task or the code, the task and the code win."""

ASK_SYSTEM = """

You may ask ONCE for code you were not shown, before you write the edits. Do so when the place to change, or \
something the change depends on, is not in the files shown: files are often shown only in part, and the names left \
out are listed after them. To ask, return `need` with one to four entries and leave `edits` empty; you then get the \
code and are asked again for the edits. Each entry has a `name` (a function, class, method as Class.method, or \
constant; "" for a whole file) and a `file` ("" when you do not know it). When everything you need is shown, leave \
`need` empty and return the edits."""

COMMIT_SCHEMA = {
    "type": "object",
    "properties": {"commits": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "risk": {"type": "integer"},
                       "needs_tests": {"type": "integer"}, "why": {"type": "string"}},
        "required": ["id", "risk", "needs_tests", "why"], "additionalProperties": False}}},
    "required": ["commits"], "additionalProperties": False,
}

ISSUE_SYSTEM = """You help maintainers triage a NEW issue report by finding EARLIER reports of the same \
problem, so the earlier discussion or fix can be reused and the new report closed as a duplicate.

You get the new report (title and the start of its body) and a short list of earlier reports \
retrieved by keyword search. Each candidate line is:
  <id> [<state>, <labels>] <title> | <start of body>
Bodies are truncated and whitespace is collapsed; stack traces and code may be cut.

For every candidate return same_problem (integer 0-100): how likely the new report describes the same \
underlying problem (same bug, same missing feature, same confusing behaviour) as that candidate.
- Shared words are not enough: the same component AND the same symptom or request are needed.
- A candidate about the same function but a different failure is low.
- A closed candidate with the same symptom is the best possible answer: it may already have a fix.
- When nothing matches, give every candidate a low score.
Return one entry per candidate id, using the ids as given."""

ISSUE_SCHEMA = {
    "type": "object",
    "properties": {"matches": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "same_problem": {"type": "integer"}},
        "required": ["id", "same_problem"], "additionalProperties": False}}},
    "required": ["matches"], "additionalProperties": False,
}

_WS = re.compile(r"\s+")
_DIFF_FILE = re.compile(r"^diff --git a/(.*?) b/(.*)$")
_SKIP = ("index ", "--- ", "+++ ", "new file", "deleted file", "similarity", "rename ", "old mode", "new mode",
         "Binary", "copy ", "dissimilarity")


def clip(text, n):
    text = _WS.sub(" ", text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def compact_diff(diff: str, keep, max_lines=40, per_file=12, width=110, context=False) -> tuple[str, int]:
    """Changed code lines only (context=True: also the unchanged lines git shows around them, starting with a
    space). Returns (text, number of changed lines left out)."""
    out, total, dropped = [], 0, 0
    skip, header, n_file = True, None, 0
    for line in diff.splitlines():
        m = _DIFF_FILE.match(line)
        if m:
            path = m.group(2)
            skip, header, n_file = not keep(path), f"# {path}", 0
            continue
        if skip or line.startswith(_SKIP) or not line:
            continue
        if line.startswith("@@"):
            ctx = line.rsplit("@@", 1)[-1].strip()
            if not ctx:
                continue
            text = "@@ " + ctx
        elif line[0] in "+-" or (context and line[0] == " "):
            body = line[1:].rstrip()
            if not body.strip():
                continue
            indent = len(body.expandtabs(4)) - len(body.expandtabs(4).lstrip())
            text = line[0] + " " * (indent // 4) + body.strip()
        else:
            continue                            # unchanged context line
        if n_file >= per_file or total >= max_lines:
            dropped += line[0] in "+-"
            continue
        if header:
            out.append(header)
            header = None
        out.append(text[:width])
        n_file += 1
        total += 1
    if dropped:
        out.append(f"… {dropped} more changed lines")
    return "\n".join(out), dropped


def cut(text, n):
    """At most n characters, whole lines, saying what was left out (unlike clip, keeps the layout)."""
    if len(text) <= n:
        return text
    head = text[:n].rsplit("\n", 1)[0]
    return f"{head}\n… cut: {text[len(head):].count(chr(10))} more diff lines"


def cut_code(text, n):
    """At most n characters, whole lines ('' when not even a few lines fit)."""
    return text if len(text) <= n else "" if n < 200 else text[:n].rsplit("\n", 1)[0] + "\n..."


def diff_of(diff: str, paths) -> str:
    """Only the file sections of a diff whose path is in `paths`."""
    out, keep = [], False
    for line in diff.splitlines():
        m = _DIFF_FILE.match(line)
        if m:
            keep = m.group(2) in paths
        if keep and not line.startswith("index "):
            out.append(line)
    return "\n".join(out)


def blamed_hunks(cause: str, fix: str) -> str:
    """The hunks of the introducing commit's diff that added a line the fix later removed or changed. Introducing
    commits are often large, so cutting them from the top would mostly show unrelated code. No match (the fix
    only moved or re-indented things): the diff as it is."""
    removed = {l[1:].strip() for l in fix.splitlines() if l.startswith("-") and not l.startswith("---")}
    removed = {l for l in removed if len(l) > 6}        # brackets and 'else:' match anywhere
    out, header, hunk = [], [], []

    def flush():
        nonlocal header
        if any(l.startswith("+") and l[1:].strip() in removed for l in hunk):
            out.extend(header + hunk)
            header = []                                  # one file header per file
        hunk.clear()

    for line in cause.splitlines():
        if line.startswith("diff --git"):
            flush()
            header = [line]
        elif line.startswith("@@"):
            flush()
            hunk.append(line)
        elif hunk:
            hunk.append(line)
    flush()
    return "\n".join(out) or cause


def _parse(resp, key=None):
    text = (resp or {}).get("text")
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if key is None else data[key]
    except (ValueError, KeyError, TypeError):
        return None


LOCALIZE_SYSTEM = """You are a senior engineer planning a code change in an open-source repository. You get a \
TASK, written before the change was made: an issue report (a bug or a request) or a pull-request \
description, with the discussion so far. You also get a short list of candidate source files as they \
are right now, each with its size and the main names it defines. You cannot see how the repository \
looks later; decide from the task and the code only.

Return the files the change will most likely MODIFY. For each file you pick:
- id: the candidate id exactly as given (f1, f2, ...)
- confidence (integer 0-100): how likely this file is modified by the change
- where: the functions, classes, options or constants to change, at most 12 words

How to decide:
- The file that IMPLEMENTS the behaviour named in the task beats files that only call it, re-export it, \
or document it. Wrappers around a command line usually keep each command's options in one module per \
command: an option or flag request lands where that command's arguments are built.
- When the task names a function, method, parameter, option, class or error message, the file that \
defines it is the strongest candidate. Error messages and tracebacks name the failing function.
- Most changes modify one source file, sometimes two or three. Pick at most three files and give the \
rest no entry. Order your picks by confidence.
- Packaging, configuration and test files are only picked when the task is clearly about them.
- If no candidate fits well, still return your best guess with a low confidence.
Return JSON only, matching the schema."""

LOCALIZE_SCHEMA = {
    "type": "object",
    "properties": {"files": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "confidence": {"type": "integer"}, "where": {"type": "string"}},
        "required": ["id", "confidence", "where"], "additionalProperties": False}}},
    "required": ["files"], "additionalProperties": False,
}

PATCH_SYSTEM = """You write the code change for a TASK in an open-source repository, as search-and-replace \
edits on the files shown. The task (an issue report or a pull-request description, with the discussion so \
far) was written before the change; the files are shown exactly as they are now, sometimes only the \
relevant parts (a line with "..." marks code left out).

Return:
- edits: a list of edits. Each edit has
  - file: the path exactly as shown after "===",
  - find: an exact, contiguous snippet copied from that file, including its indentation, long enough to \
occur exactly once in the file (usually 2 to 6 lines),
  - replace: the new text for that snippet.
- summary: one sentence saying what the change does.

Rules:
- Make the smallest change that does what the task asks. Keep the file's style, naming and indentation.
- Do not reformat or reorder code you are not changing, and do not touch unrelated code.
- To add new code, use an edit whose find is an existing nearby line and whose replace keeps that line \
and adds the new code before or after it.
- Never copy the "..." markers or the "===" headers into find or replace.
- Each find must match the file as shown, character for character; an edit whose find does not match \
exactly once is dropped.
- Prefer changing the implementation over adding workarounds in callers. Add or adjust a parameter, a \
default, a check or a branch where the behaviour is decided.
Return JSON only, matching the schema."""

RETRY_REQUEST = """YOUR FIRST ANSWER to this task could not be applied completely.

Your edits:
{edits}

Problems:
{errors}

Answer again with ALL the edits of the change, the ones that had no problem included: nothing from the first answer \
is kept. Edits are applied in order, each to the result of the one before it."""

PATCH_SCHEMA = {
    "type": "object",
    "properties": {"edits": {"type": "array", "items": {
        "type": "object",
        "properties": {"file": {"type": "string"}, "find": {"type": "string"}, "replace": {"type": "string"}},
        "required": ["file", "find", "replace"], "additionalProperties": False}},
        "summary": {"type": "string"}},
    "required": ["edits", "summary"], "additionalProperties": False,
}

ASK_SCHEMA = {
    "type": "object",
    "properties": {"need": {"type": "array", "items": {
        "type": "object", "properties": {"name": {"type": "string"}, "file": {"type": "string"}},
        "required": ["name", "file"], "additionalProperties": False}}, **PATCH_SCHEMA["properties"]},
    "required": ["need", *PATCH_SCHEMA["required"]], "additionalProperties": False,
}

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


def excerpt(text: str, where: str, max_lines: int = 300, window: int = 60) -> str:
    """The whole file when it is short; otherwise the parts around the names Claude said it would change."""
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    names = set(_IDENT.findall(where or ""))
    starts = [i for i, l in enumerate(lines) if any(re.match(rf"\s*(?:async\s+def|def|class)\s+{re.escape(n)}\b", l) for n in names)]
    if not starts:
        return "\n".join(lines[:max_lines]) + "\n..."
    keep = set()
    for s in starts:
        keep.update(range(max(0, s - 5), min(len(lines), s + window)))
    out, prev = [], -2
    for i in sorted(keep)[:max_lines]:
        if i != prev + 1:
            out.append("...")
        out.append(lines[i])
        prev = i
    return "\n".join(out) + ("\n..." if prev < len(lines) - 1 else "")


def edited_files(code, edits, allowed, errors=None):
    """Apply search/replace edits to copies of the files; returns ({path: new text}, applied, failed). When `errors` is a
    list, one (edit number, reason) is added to it for each failed edit."""
    new, applied, failed = {}, 0, 0
    errors = [] if errors is None else errors
    for i, e in enumerate(edits or [], 1):
        p = e.get("file")
        if p not in allowed:
            failed += 1
            errors.append((i, f"{p} is not one of the files shown"))
            continue
        cur = new[p] if p in new else code.read(p)
        find = e.get("find") or ""
        if find and cur.count(find) == 1:
            new[p] = cur.replace(find, e.get("replace") or "", 1)
            applied += 1
        else:
            new.setdefault(p, cur)
            failed += 1
            n = cur.count(find) if find else 0
            errors.append((i, "find is empty" if not find else "find does not occur in the file" if not n else
                           f"find occurs {n} times in the file; it must occur exactly once, so include more of the lines around it"))
    return new, applied, failed


def apply_edits(code, edits, allowed, errors=None):
    """edited_files as a patch: (unified diff or None, applied, failed)."""
    new, applied, failed = edited_files(code, edits, allowed, errors)
    parts = []
    for p, text in new.items():
        old = code.read(p)
        if text != old:
            diff = difflib.unified_diff(old.splitlines(True), text.splitlines(True), f"a/{p}", f"b/{p}", n=0)
            parts.extend(l if l.endswith("\n") else l + "\n" for l in diff)
    return "".join(parts) or None, applied, failed


class ClaudeInsight(KBHeuristic):
    name = "claude_insight"

    def __init__(self, prefilter=0.5, min_llm=3, max_llm=12, diff_lines=40, per_file=12, issue_pool=8,
                 gate_ratio=2.0, effort="low", measure_naive=True, change_pool=8, patch_files=2, patch_lines=300,
                 patch_effort="medium", write_patches=True, memory=False, notes_per_request=6, note_chars=320,
                 notes_per_packet=2, note_kinds=None, use_kb=True, kb_select=None, kb_facts=None, arch_context=False,
                 review_all=False, blend=None, anonymize=None, evidence=False, diff_context=False,
                 whole_functions=False, structured=False, scorer="llm", learn_window=180, learn_min_pos=5, change_history=False,
                 full_diff=False, bug_pairs=False, full_diff_chars=40_000,
                 max_pairs=3, pair_diff_chars=3_000, max_request_chars=150_000,
                 change_kb=None, knowledge_chars=6_000, extra_files=4, patch_retry=False, code_chars=CODE_CHARS):
        super().__init__()
        # change_history: Output 8 shortlist from kb_history (files that similar past work changed) instead of kb_heuristic
        self.history = KBHistory() if change_history else None
        # memory: False | True/"real" (the notes as written) | "generic" / "shuffled" (placebo controls, see _placebo)
        if memory not in (False, True, "real", "generic", "shuffled"):
            raise ValueError(f"memory must be one of False, True, real, generic, shuffled; got {memory!r}")
        self.memory, self.notes_per_request, self.note_chars = memory, notes_per_request, note_chars
        # notes_per_packet: commit review puts each commit's notes inside its own packet
        # note_kinds: only these note kinds are retrieved (None = all; e.g. ("model_miss", "model_false_alarm"))
        self.notes_per_packet = notes_per_packet
        self.note_kinds = tuple(note_kinds.split(",")) if isinstance(note_kinds, str) else (tuple(note_kinds) if note_kinds else None)
        self.change_pool, self.patch_files, self.patch_lines = change_pool, patch_files, patch_lines
        self.patch_effort, self.write_patches = patch_effort, write_patches
        self.patch_retry = patch_retry      # one more request when an edit of the patch does not apply
        self.prefilter, self.min_llm, self.max_llm = prefilter, min_llm, max_llm
        # review_all: Claude reads every code commit of the step, not just the heuristic's top half (the default
        #   lets it only re-order a short list the formula already chose, so it cannot add anything outside it)
        # blend: None = Claude's risk orders the reviewed commits alone (default); w in [0,1] = rank-average of
        #   Claude's risk (weight w) and the heuristic score (weight 1-w) over the reviewed commits
        if blend is not None and not 0 <= blend <= 1:
            raise ValueError(f"blend must be between 0 and 1; got {blend!r}")
        self.review_all, self.blend = review_all, blend
        # more evidence per commit (both off by default, so default prompts are unchanged):
        # full_diff: the whole diff, capped at full_diff_chars, instead of diff_lines changed lines
        # bug_pairs: up to max_pairs (introducing commit, fix) pairs already known at T for the commit's files
        # With either on, a step's packets are split into requests of at most max_request_chars, to stay well
        # under Haiku 5.5's 100k-token price step.
        if full_diff and (whole_functions or diff_context):
            raise ValueError("full_diff and whole_functions / diff_context each choose how the diff is shown; use one")
        self.full_diff, self.bug_pairs = full_diff, bug_pairs
        self.full_diff_chars, self.max_pairs, self.pair_diff_chars = full_diff_chars, max_pairs, pair_diff_chars
        self.max_request_chars = max_request_chars
        self._introducers, self._history_diffs = {}, {}     # of released commits: they never change
        # change_kb: one of KNOWLEDGE, or None = the original prompts and heuristic shortlist (tm nextchange)
        self.change_kb, self.knowledge_chars = change_kb, knowledge_chars
        # extra_files: how many candidates the arms "more", "files" and "wiki+files" add to the change_pool
        self.extra_files, self._suggester, self._precedents = extra_files, None, None
        self.code_chars = code_chars        # whole files the arms full and max start with, in characters
        self.diff_lines, self.per_file = diff_lines, per_file
        self.issue_pool, self.gate_ratio, self.effort = issue_pool, gate_ratio, effort
        self.measure_naive = measure_naive
        # use_kb=False is the control for "how much does the knowledge base help Claude": the commits Claude
        # reviews are a seeded random sample (same number) instead of the KB's riskiest, packets carry no
        # history (file commits/fixes, author experience), and unreviewed commits are ordered at random
        self.use_kb = use_kb
        # the two ways Claude uses the KB, switchable on their own to see which one helps:
        # kb_select = the KB picks which commits Claude reviews; kb_facts = file/author history in each packet
        self.kb_select = use_kb if kb_select is None else kb_select
        self.kb_facts = use_kb if kb_facts is None else kb_facts
        # arch_context: architecture facts from the code at T (who imports the file, import cycles, tests)
        self.arch_context, self._arch, self._arch_step = arch_context, None, (None, {}, set())
        # anonymize: names that identify the project (package, owner), masked in every commit packet together
        # with PR numbers, so the model cannot recognise the repository (memorisation control)
        terms = anonymize.split(",") if isinstance(anonymize, str) else (anonymize or [])
        self._anon = [re.compile(r"[_\- ]".join(re.escape(p) for p in re.split(r"[_\- ]", t.strip())), re.I)
                      for t in terms if t.strip()]
        # evidence: function-level history, earlier fixes in the same functions, bugs already traced to the commit,
        # files usually changed with it that were left out, PR / issue context (kb/evidence.py); diff_context: the
        # unchanged lines git shows around each change
        # deep knowledge base (kb/bugs.py): function-level diffs, evidence facts and the bug records with similar-bug
        # search, shared by the packets (evidence) and the learned scorer
        if scorer not in ("llm", "learned"):
            raise ValueError(f"scorer must be llm or learned, got {scorer!r}")
        from .kb.bugs import DeepKB
        self.deep = DeepKB() if (evidence or scorer == "learned") else None
        self.evidence = self.deep.ev if evidence else None
        # structured: Claude answers kind / areas / incomplete / resembles besides the scores (COMMIT_SCHEMA_V2)
        # scorer: llm = Claude's score orders the reviewed commits; learned = a model fitted at every step on commits
        #   whose outcome is known at T combines Claude's answers with the knowledge base (kb/learn.py)
        self.structured, self.scorer, self.learned = structured, scorer, None
        if scorer == "learned":
            from .kb.learn import KB_FEATURES, LLM_FEATURES, LearnedRisk
            self.learned = LearnedRisk(self.deep, KB_FEATURES + LLM_FEATURES, window_days=learn_window, min_pos=learn_min_pos)
        self.diff_context = diff_context
        self.whole_functions = whole_functions      # the diff shows every changed function whole
        self.stats = Counter()
        self._review_key, self._review = None, None
        self._diffs = (None, {})      # diffs of the current step, fetched from the host once

    # ---- insight memory: notes written at earlier steps (kb/memory.py), read at this step ----
    def _sys(self, base):
        return base + MEMORY_SYSTEM if self.memory else base

    def _notes(self, view, paths=(), text="", k=None):
        """Notes dated <= T that are relevant to these files / this text, as a prompt block ('' when none).
        They go in the user turn, so the cached system prompt stays fixed."""
        mem = getattr(view, "memory", None) if self.memory else None
        if mem is None or view.as_of is None:
            return ""
        notes = mem.retrieve(view.as_of, paths=paths, text=text, k=k or self.notes_per_request, kinds=self.note_kinds)
        if not notes:
            return ""
        if self.memory in ("generic", "shuffled"):
            notes = self._placebo(mem, notes, view.as_of)
        block = "NOTES FROM EARLIER STEPS (dated; may be outdated):\n" + mem.render(
            [{**n, "claim": clip(n["claim"], self.note_chars)} for n in notes]) + "\n\n"
        self.stats["notes_used"] += len(notes)
        self.stats["notes_requests"] += 1
        self.stats["notes_chars"] += len(block)
        return block

    GENERIC = {"file_hotspot": "changed before; changes here deserve extra review and tests.",
               "model_miss": "an earlier judgement about a change here was checked later; review changes here with care.",
               "model_false_alarm": "an earlier judgement about a change here was checked later; review changes here with care."}

    def _placebo(self, mem, notes, as_of):
        """Control for the memory experiment: the same notes are retrieved (same files, same dates, same
        count, same place in the prompt) but their content is replaced.
        generic:  "<files>: <a fixed sentence for the note's kind>"  (no facts, same nudge)
        shuffled: the fact part of a different note of the same kind, deterministically chosen (wrong
                  facts for these files). Both keep the note's own date and files."""
        out = []
        for n in notes:
            where = n["claim"].split(": ", 1)[0] if ": " in n["claim"] else (n["scope"][0] if n["scope"] else n["id"])
            if self.memory == "shuffled":
                others = [m for m in mem.active(as_of) if m["kind"] == n["kind"] and m["id"] != n["id"]]
                if others:
                    m = others[zlib.crc32(f"{n['id']}@{as_of}".encode()) % len(others)]
                    out.append({**n, "claim": f"{where}: {m['claim'].split(': ', 1)[-1]}"})
                    continue
            out.append({**n, "claim": f"{where}: {self.GENERIC.get(n['kind'], self.GENERIC['file_hotspot'])}"})
        return out

    # ---- Outputs 1 + 2: one batched review per step ----
    def _packet(self, view, kb, cid, sha, f, compact=True, notes=""):
        c = kb.commit(sha)
        code = [x for x in kb.commit_files(sha) if not x["is_test"] and not x["is_doc"]]
        lines = [f"{cid} | {clip(c['message'].splitlines()[0] if c['message'] else '', 100)}"]
        if self.kb_facts:
            lines.append(f"author: {f['author_prior_commits']} earlier commits in this repo")
        lines.append("files:")
        fan, cyc = self._arch_facts(view)
        for x in code[:8]:
            arch = (f" imported_by={fan.get(x['path'], 0)}" + (" in_import_cycle" if x["path"] in cyc else "")
                    + f" tests_import_it={len(self._arch.tested_by.get(x['path'], ()))}") if self.arch_context and self._arch else ""
            if self.kb_facts:
                h = kb.file_stats(x["path"], exclude_sha=sha)
                lines.append(f"  {x['path']} +{x['added'] or 0}/-{x['deleted'] or 0} hist={h['commits']}c/{h['fixes']}f{arch}")
            else:
                lines.append(f"  {x['path']} +{x['added'] or 0}/-{x['deleted'] or 0}{arch}")
        if len(code) > 8:
            lines.append(f"  … {len(code) - 8} more code files")
        lines.append(f"tests touched: {'yes' if f['touches_tests'] else 'no'}")
        if self.evidence is not None and compact:
            lines += self.evidence.lines(view, kb, sha, [x["path"] for x in code], [x["path"] for x in kb.commit_files(sha)],
                                         bugkb=self.deep.bugs)
        if notes:
            lines.append(notes.rstrip("\n"))
        if self._diffs[0] != view.as_of:
            self._diffs = (view.as_of, {})
        whole = self.whole_functions and compact          # the naive-size count still uses the plain diff
        raw = self._diffs[1].get((sha, whole))
        if raw is None:
            raw = self._diffs[1][(sha, whole)] = view.diff(sha, whole=True) if whole else view.diff(sha)
        paths = {x["path"] for x in code}
        if compact and self.full_diff:
            d = cut(raw.strip(), self.full_diff_chars)
            self.stats["diffs_cut"] += len(raw.strip()) > self.full_diff_chars
        elif compact:
            d, _ = compact_diff(raw, lambda p: p in paths, self.diff_lines, self.per_file, context=self.diff_context)
        else:
            d = raw
        self.stats["diff_chars_raw"] += len(raw)
        self.stats["diff_chars_sent" if compact else "diff_chars_naive"] += len(d)
        lines.append("diff:\n" + d if d else "diff: (no code lines)")
        if compact and self.bug_pairs:
            pairs = self._bug_pairs(view, kb, sha, paths)
            if pairs:
                lines.append(pairs)
        text = "\n".join(lines)
        if self._anon:
            for rx in self._anon:
                text = rx.sub("pkg", text)
            text = re.sub(r"\(#\d+\)|#\d{2,}\b", "", text)
            self.stats["anonymized_packets"] += 1
        return text

    # ---- earlier bugs in the same files: (introducing commit, fix) pairs known at T ----
    def _bug_pairs(self, view, kb, sha, paths):
        """The newest fixes on these files, each with the latest commit blamed for it in a shared file.
        Only fixes the KB knows at T; the host refuses to blame or diff anything not released."""
        shared = lambda s: {x["path"] for x in kb.commit_files(s)} & paths
        fixes = sorted({f for p in paths for f in kb.fixes_of(p) if f != sha},
                       key=lambda f: (-kb.commit(f)["ts"], f))
        blocks = []
        for fix in fixes[:4 * self.max_pairs]:      # some fixes cannot be traced; do not blame the whole history
            if len(blocks) >= self.max_pairs:
                break
            if fix not in self._introducers:
                self._introducers[fix] = view.introducers(fix)
            common = shared(fix)
            causes = [s for s in self._introducers[fix] if s != fix and kb.commit(s) and shared(s) & common]
            if not causes:
                continue
            cause = max(causes, key=lambda s: (kb.commit(s)["ts"], s))
            files = shared(cause) & common
            part = [f"-- bug {len(blocks) + 1}" + (" (THIS COMMIT introduced it)" if cause == sha else "")]
            diffs = []
            for s in (cause, fix):
                if s not in self._history_diffs:
                    self._history_diffs[s] = view.diff(s)
                diffs.append(diff_of(self._history_diffs[s], files))
            diffs[0] = blamed_hunks(*diffs)
            for label, s, d in zip(("introduced by", "fixed by"), (cause, fix), diffs):
                message = kb.commit(s)["message"] or ""
                part.append(f"{label}: {clip(message.splitlines()[0] if message else '', 100)}")
                part.append(cut(d, self.pair_diff_chars))
            blocks.append("\n".join(part))
        if not blocks:
            return ""
        self.stats["bug_pairs_sent"] += len(blocks)
        self.stats["packets_with_bug_pairs"] += 1
        return "EARLIER BUGS IN THESE FILES:\n" + "\n".join(blocks)

    def _batches(self, packets):
        """[(id, packet text)] -> requests. One per step by default; size-capped with more evidence."""
        if not (self.full_diff or self.bug_pairs):
            return [packets]
        out, size = [[]], 0
        for cid, text in packets:
            if out[-1] and size + len(text) > self.max_request_chars:
                out.append([])
                size = 0
            out[-1].append((cid, text))
            size += len(text) + 2
        return out

    def _reviewed(self, view, candidates):
        key = (view.as_of, tuple(c["sha"] for c in candidates))
        if key == self._review_key:
            return self._review
        kb = self.kb(view)
        if self.deep is not None:
            self.deep.refresh(view, kb)
        feats = {c["sha"]: kb.commit_features(c["sha"]) for c in candidates}
        code = [s for s, f in feats.items() if not f["docs_only"] and f["n_code_files"]]
        m = len(code) if self.review_all else max(self.min_llm, min(self.max_llm, math.ceil(self.prefilter * len(candidates))))
        rank = (lambda s: -self.risk_score(feats[s])) if self.kb_select else (lambda s: self._coin(view, s))
        by_risk = sorted(code, key=rank)[:m]
        by_tests = sorted((s for s in code if self.needs_tests_candidate(feats[s])),
                          key=(lambda s: -self.tests_score(feats[s])) if self.kb_select else (lambda s: self._coin(view, s)))[:m]
        chosen = list(dict.fromkeys(by_risk + by_tests))
        self.stats["commits_seen"] += len(candidates)
        self.stats["commits_sent"] += len(chosen)
        if self.measure_naive:   # what "every candidate, full diff, one request each" would have sent
            for i, s in enumerate(feats):
                if s in kb._commits:
                    self.stats["naive_chars"] += len(COMMIT_SYSTEM) + len(self._packet(view, kb, f"c{i + 1}", s, feats[s], compact=False))
            self.stats["naive_requests"] += len(feats)
        result = {}
        if chosen:
            ids = {f"c{i + 1}": s for i, s in enumerate(chosen)}
            code_paths = lambda s: [x["path"] for x in kb.commit_files(s) if not x["is_test"] and not x["is_doc"]]
            packets = [(cid, self._packet(view, kb, cid, s, feats[s],
                                          notes=self._notes(view, paths=code_paths(s), k=self.notes_per_packet)))
                       for cid, s in ids.items()]
            system = self._sys(COMMIT_SYSTEM + (EVIDENCE_SYSTEM if self.evidence is not None else "")
                               + (FULL_DIFF_SYSTEM if self.full_diff else "") + (BUG_PAIRS_SYSTEM if self.bug_pairs else "")
                               + (STRUCTURED_SYSTEM if self.structured else ""))
            for batch in self._batches(packets):
                user = "\n\n".join(text for _, text in batch)
                self.stats["requests"] += 1
                self.stats["prompt_chars"] += len(system) + len(user)
                self.stats["system_chars"] += len(system)
                self.stats["max_request_chars"] = max(self.stats["max_request_chars"], len(system) + len(user))
                resp = view.llm(system=system, user=user, schema=COMMIT_SCHEMA_V2 if self.structured else COMMIT_SCHEMA,
                                effort=self.effort,
                                max_tokens=max(4000, 90 * len(batch)), tag="commits")
                rows = _parse(resp, "commits")
                if rows is None:    # a half-scored step would mix two rankings: the whole step falls back
                    self.stats["fallback_requests"] += 1
                    result = None
                    continue
                for r in rows:
                    s = ids.get(str(r.get("id")))
                    if s and result is not None:
                        result[s] = {"risk": max(0, min(100, int(r.get("defect" if self.structured else "risk", 0)))),
                                     "needs_tests": max(0, min(100, int(r.get("needs_tests", 0)))),
                                     "why": clip(r.get("why", ""), 120)}
                        if self.structured:
                            result[s].update(kind=r.get("kind") if r.get("kind") in KINDS else "",
                                             areas=[a for a in (r.get("areas") or []) if a in AREAS][:3],
                                             incomplete=bool(r.get("incomplete")), resembles=clip(r.get("resembles", ""), 12))
            self.stats["llm_scored"] += len(result or {})
        self._review_key, self._review = key, result
        return result

    def _arch_facts(self, view):
        """(fan-in per module, modules in an import cycle) from the code at T, once per step."""
        if not self.arch_context:
            return {}, set()
        if self._arch_step[0] != view.as_of:
            code = getattr(view, "code", None)
            if code is None:
                return {}, set()
            from .system.arch import Architecture
            code.refresh()
            if self._arch is None:
                self._arch = Architecture(code)
            self._arch.refresh()
            self._arch_step = (view.as_of, dict(self._arch.fan_in()), {p for c in self._arch.cycles() for p in c})
        return self._arch_step[1], self._arch_step[2]

    @staticmethod
    def _coin(view, sha):
        """Deterministic pseudo-random number per (T, commit): the no-KB control's ordering."""
        return zlib.crc32(f"{view.as_of}:{sha}".encode()) / 2 ** 32

    @staticmethod
    def _pct(values):
        """{key: percentile rank in [0,1]} of a score dict; ties share their average rank."""
        items = sorted(values.items(), key=lambda kv: kv[1])
        n, out, i = len(items), {}, 0
        while i < n:
            j = i
            while j + 1 < n and items[j + 1][1] == items[i][1]:
                j += 1
            for k in range(i, j + 1):
                out[items[k][0]] = ((i + j) / 2) / (n - 1) if n > 1 else 0.5
            i = j + 1
        return out

    def _order(self, hscore, claude, hn):
        """Score for each reviewed commit: Claude alone (default) or the rank-average with the heuristic."""
        if self.blend is None:
            return {s: c / 100 + 1e-3 * hn[s] for s, c in claude.items()}
        pc, ph = self._pct(claude), self._pct({s: hscore[s] for s in claude})
        return {s: self.blend * pc[s] + (1 - self.blend) * ph[s] + 1e-3 * hn[s] for s in claude}

    @staticmethod
    def _norm(scores):
        lo, hi = min(scores.values(), default=0), max(scores.values(), default=0)
        return {s: (v - lo) / (hi - lo) if hi > lo else 0.0 for s, v in scores.items()}

    def risky_commits(self, view, candidates):
        kb = self.kb(view)
        h = {c["sha"]: (self.risk_score(kb.commit_features(c["sha"])) if self.kb_select else self._coin(view, c["sha"]))
             for c in candidates}
        rev = self._reviewed(view, candidates)
        if self.learned is not None:      # Claude's answers become inputs of a model learned on closed outcomes
            p = self.learned.rank(view, kb, candidates, llm=rev or {})
            self.stats["learned"] = self.learned.stats
            if p is not None:
                return [Flag(s, p[s], (rev or {}).get(s, {}).get("why", "")) if s in p else Flag(s, -1.0) for s in h]
        if rev is None:   # no LLM answer: exactly the heuristic ranking
            return [Flag(s, v) for s, v in h.items()]
        hn = self._norm(h)
        ordered = self._order(h, {s: r["risk"] for s, r in rev.items() if s in h}, hn)
        out = []
        for s in h:     # reviewed commits rank above unreviewed ones; Claude (or the blend) orders them
            r = rev.get(s)
            out.append(Flag(s, 1 + ordered[s], r["why"]) if r else Flag(s, 0.999 * hn[s]))
        return out

    def missing_tests(self, view, candidates):
        kb = self.kb(view)
        feats = {c["sha"]: kb.commit_features(c["sha"]) for c in candidates}
        h = {s: self.tests_score(f) for s, f in feats.items() if self.needs_tests_candidate(f)}
        rev = self._reviewed(view, candidates)
        if rev is None:
            return [Flag(s, v) for s, v in h.items()]
        hn = self._norm(h)
        ordered = self._order(h, {s: r["needs_tests"] for s, r in rev.items() if s in h}, hn)
        out = []
        for s in h:
            r = rev.get(s)
            out.append(Flag(s, 1 + ordered[s], r["why"]) if r else Flag(s, 0.999 * hn[s]))
        return out

    # ---- Output 3: BM25 retrieve, Claude rerank when ambiguous ----
    def similar_issues(self, view, issue, k):
        kb = self.kb(view)
        base = super().similar_issues(view, issue, max(k, self.issue_pool))   # explicit #refs first, then BM25
        self.stats["issue_queries"] += 1
        text = f"{issue['title']} {issue['body'] or ''}"
        bm = kb.search_issues(text, k=max(k, self.issue_pool), exclude={issue["number"]})
        if self.measure_naive:
            pool = kb.search_issues(text, k=20, exclude={issue["number"]})
            self.stats["naive_chars"] += len(ISSUE_SYSTEM) + len(text) + sum(
                len(kb.issues[n]["title"]) + len(kb.issues[n]["body"]) for n, _ in pool)
            self.stats["naive_requests"] += 1
        ambiguous = len(bm) > 1 and bm[0][1] < self.gate_ratio * bm[1][1]
        if not ambiguous:
            self.stats["issue_gated"] += 1
            return base[:k]
        ids = {f"i{i + 1}": n for i, (n, _) in enumerate(bm)}
        cand = []
        for cid, n in ids.items():
            info = kb.issues[n]
            tags = ", ".join([kb.issue_state.get(n, "open")] + kb.labels(n)[:3])
            cand.append(f"{cid} [{tags}] {clip(info['title'], 100)} | {clip(info['body'], 180)}")
        user = (self._notes(view, text=text, k=3)
                + f"NEW: {clip(issue['title'], 140)}\n{clip(issue['body'], 500)}\n\nCANDIDATES:\n" + "\n".join(cand))
        system = self._sys(ISSUE_SYSTEM)
        self.stats["requests"] += 1
        self.stats["issue_llm"] += 1
        self.stats["prompt_chars"] += len(system) + len(user)
        self.stats["system_chars"] += len(system)
        rows = _parse(view.llm(system=system, user=user, schema=ISSUE_SCHEMA, effort=self.effort,
                               max_tokens=2000, tag="issues"), "matches")
        if rows is None:
            self.stats["fallback_requests"] += 1
            return base[:k]
        llm = {ids[str(r.get("id"))]: int(r.get("same_problem", 0)) for r in rows if str(r.get("id")) in ids}
        explicit = [f.target for f in base if f.score > (bm[0][1] if bm else 0)]   # boosted #refs stay on top
        pos = {n: i for i, (n, _) in enumerate(bm)}
        rest = sorted((n for n in pos if n not in explicit), key=lambda n: (-llm.get(n, -1), pos[n]))
        order = explicit + rest
        return [Flag(n, float(len(order) - i)) for i, n in enumerate(order[:k])]

    # ---- Output 8: predict the next code change ----
    def predict_change(self, view, task, k):
        """1. KB heuristic shortlists files (BM25 over the code at T). 2. Claude picks the files from that
        shortlist, seeing only paths, sizes and defined names (cheap). 3. Claude writes search/replace
        edits for its top picks, seeing only those files (or the parts around the names it chose).
        No LLM answer (dry run, budget, error) = the heuristic's ranking and no patch."""
        mode = arm = task.get("knowledge", self.change_kb)
        if mode is not None and mode not in KNOWLEDGE:
            raise ValueError(f"knowledge must be one of {', '.join(KNOWLEDGE)}; got {mode!r}")
        if mode in ("full", "max"):
            return FullContext(self, self.code_chars).solve(view, task, task_text(task, 100_000), mode == "max", k)
        mode, extra = KNOWLEDGE_ARMS.get(mode, (None, None))
        if mode is None:
            base = (self.history or super()).predict_change(view, task, max(k, self.change_pool))["files"]
        else:       # the KB must not pick the files either, or the "none" arm would still be using it
            base = self.code_shortlist(view, task, max(k, self.change_pool))
        pool, text = base[:self.change_pool], task_text(task, 2500)
        info = {"knowledge": mode, "added": [], "answered": False, "knowledge_chars": [], "sections": []}
        if extra:
            info["added"] = self._extra_candidates(view, task, text, pool, extra, info)
            pool = pool + info["added"]
            base = list(dict.fromkeys(pool + base))
        info["shortlist"] = pool
        self.stats["change_tasks"] += 1
        if not base:
            return {"files": [], "info": info}
        ids = {f"f{i + 1}": p for i, p in enumerate(pool)}
        lines = []
        for cid, p in ids.items():
            body = view.code.read(p)
            lines.append(f"{cid} {p} ({body.count(chr(10)) + 1} lines): {', '.join(view.code.outline(p)) or '-'}")
        known = self._knowledge(view, task, text, list(ids.values()), mode, info)
        user = (self._notes(view, paths=list(ids.values()), text=text, k=4) + known
                + f"TASK ({task['kind']} #{task['number']}):\n{text}\n\nCANDIDATE FILES:\n" + "\n".join(lines))
        if self.measure_naive:   # naive: the task plus every shortlisted file in full, one big request
            self.stats["change_naive_chars"] += len(PATCH_SYSTEM) + len(text) + sum(len(view.code.read(p)) for p in ids.values())
        self.stats["requests"] += 1
        system = self._sys(LOCALIZE_SYSTEM) + self._knowledge_system(mode, known)
        self.stats["change_prompt_chars"] += len(system) + len(user)
        self.stats["system_chars"] += len(system)
        rows = _parse(view.llm(system=system, user=user, schema=LOCALIZE_SCHEMA, effort=self.effort,
                               max_tokens=2000, tag="localize"), "files")
        if rows is None:
            self.stats["fallback_requests"] += 1
            if self.write_patches:   # what the patch request would have cost, had Claude picked the heuristic's top files
                self.stats["patch_est_chars"] += len(PATCH_SYSTEM) + len(known) + len(text) + sum(
                    len(excerpt(view.code.read(p), "", self.patch_lines)) + 12 for p in base[:self.patch_files])
                if arm in ASK_ARMS:
                    self._estimate_ask(len(PATCH_SYSTEM) + len(known) + len(text) + sum(
                        len(excerpt(view.code.read(p), "", self.patch_lines)) for p in base[:self.patch_files]))
            return {"files": base[:k], "preview": user[:1800], "info": info}   # the request Claude would have received
        picks = sorted((r for r in rows if str(r.get("id")) in ids), key=lambda r: -int(r.get("confidence", 0)))
        chosen = [ids[str(r["id"])] for r in picks]
        where = {ids[str(r["id"])]: str(r.get("where", "")) for r in picks}
        ranked = list(dict.fromkeys(chosen + base))[:k]
        to_edit = chosen[:self.patch_files]
        if not self.write_patches or not to_edit:
            info["answered"] = True
            return {"files": ranked, "why": "; ".join(f"{p}: {where[p]}" for p in to_edit), "info": info}
        blocks = [f"=== {p} ===\n{excerpt(view.code.read(p), where.get(p, ''), self.patch_lines)}" for p in to_edit]
        known = self._knowledge(view, task, text, to_edit, mode, info, where=" ".join(where[p] for p in to_edit), pool=pool)
        system2 = PATCH_SYSTEM + self._knowledge_system(mode, known)
        user2 = known + f"TASK ({task['kind']} #{task['number']}):\n{text}\n\nFILES:\n" + "\n\n".join(blocks)
        if arm in ASK_ARMS:
            user2, to_edit = self._ask(view, task, system2, user2, to_edit, blocks, mode, info)
            if user2 is None:           # no answer to the first request
                self.stats["fallback_requests"] += 1
                return {"files": ranked, "info": info}
        self.stats["requests"] += 1
        self.stats["change_prompt_chars"] += len(system2) + len(user2)
        self.stats["system_chars"] += len(system2)
        data = info.pop("first_answer", None) or _parse(view.llm(system=system2, user=user2, schema=PATCH_SCHEMA,
                                                                effort=self.patch_effort, max_tokens=8000, tag="patch"))
        if not data:
            self.stats["fallback_requests"] += 1
            return {"files": ranked, "info": info}
        info["answered"] = True
        errors = []
        patch, ok, bad = apply_edits(view.code, data.get("edits"), set(to_edit), errors)
        if bad and self.patch_retry:
            data, patch, ok, bad = self._retry_patch(view, system2, user2, data, errors, to_edit, info, (patch, ok, bad))
        self.stats["edits_applied"] += ok
        self.stats["edits_failed"] += bad
        self.stats["patches"] += bool(patch)
        return {"files": ranked, "patch": patch, "why": clip(data.get("summary", ""), 160), "info": info}

    def _retry_patch(self, view, system, user, data, errors, to_edit, info, first):
        """Claude sees what did not apply and answers once more. It learns only whether its text matches the files it was
        shown, nothing about the real change. The new answer counts only if more of it applies: at least one edit, and
        no more failed edits than before."""
        self.stats["requests"] += 1
        self.stats["patch_retries"] += 1
        info["retry"] = "failed"
        ask = user + "\n\n" + RETRY_REQUEST.format(edits=json.dumps(data["edits"], indent=1, ensure_ascii=False),
                                                   errors="\n".join(f"- edit {i}: {why}" for i, why in errors))
        self.stats["change_prompt_chars"] += len(system) + len(ask)
        self.stats["system_chars"] += len(system)
        again = _parse(view.llm(system=system, user=ask, schema=PATCH_SCHEMA, effort=self.patch_effort, max_tokens=8000, tag="patch_retry"))
        if not again:                       # error, budget or dry run: the task does not count, as without a first answer
            info["retry"], info["answered"] = "no answer", False
        else:
            patch, ok, bad = apply_edits(view.code, again.get("edits"), set(to_edit))
            if patch and bad <= first[2]:
                info["retry"] = "fixed" if not bad else "partly fixed"
                self.stats["patch_retries_used"] += 1
                return again, patch, ok, bad
        return (data, *first)

    # ---- asking once for more code (ASK_ARMS) ----
    def _estimate_ask(self, chars):
        """A dry run cannot know whether Claude asks; the estimate assumes that it always does and gets the most."""
        self.stats["ask_est_chars"] += chars + ASK_CHARS
        self.stats["ask_est_calls"] += 1

    def _ask(self, view, task, system, user, to_edit, blocks, mode, info):
        """-> (the patch request to send, the files it may edit). Claude either answers at once (kept in
        info["first_answer"], no second request) or names what it is missing, and the request is repeated with that
        code. It learns only what the repository holds at T; with the KB, also the past changes to what it named."""
        hidden = []
        for p, block in zip(to_edit, blocks):
            shown = set(DEF_RE.findall(block))
            left = [n for n in dict.fromkeys(DEF_RE.findall(view.code.read(p))) if n not in shown]
            if left or block.endswith("\n..."):
                hidden.append(f"{p}: {', '.join(left[:80]) or 'more code without names of its own'}" + (f" and {len(left) - 80} more" if len(left) > 80 else ""))
        first = user + ("\n\nNOT SHOWN IN THESE FILES (you may ask for them):\n" + "\n".join(hidden) if hidden else "")
        ask_system = system + ASK_SYSTEM
        self.stats["requests"] += 1
        self.stats["change_prompt_chars"] += len(ask_system) + len(first)
        self.stats["system_chars"] += len(ask_system)
        info["asked"], info["partly_shown"] = [], bool(hidden)
        resp = view.llm(system=ask_system, user=first, schema=ASK_SCHEMA, effort=self.patch_effort, max_tokens=8000, tag="ask")
        data = _parse(resp)
        if not data:
            if (resp or {}).get("dry_run"):
                self._estimate_ask(len(system) + len(user))
            return None, to_edit
        need = [n for n in data.get("need") or [] if n.get("name") or n.get("file")][:ASK_ITEMS]
        if not need:
            info["first_answer"] = data
            return user, to_edit
        self.stats["asks"] += 1
        parts, used, files, given = [], 0, list(to_edit), set()
        for n in need:
            name, path = str(n.get("name") or "").strip(), str(n.get("file") or "").strip()
            got = find(view.code, name, path, prefer=to_edit)
            info["asked"].append({"name": name, "file": path, "found": got["file"] if got else None})
            if got is None:
                parts.append(f"=== {name or path} ===\n(not found in the repository)")
                continue
            if (got["file"], got["name"]) in given:
                continue
            given.add((got["file"], got["name"]))
            head = f"=== {got['file']} ===\n" + (f"... {got['name']}:\n" if got["name"] else "")
            body = cut_code(got["text"], ASK_CHARS - used - len(head))
            if not body:
                parts.append(f"=== {name or path} ===\n(left out: the answer is already long)")
                continue
            if mode in ("kb2", "kb2-shuffled"):
                past = self.precedents(view).history(view, got["file"], got["name"], own_numbers(self.kb(view), task["number"]),
                                                     shuffled=mode != "kb2", seed=f"{view.as_of}:{task['number']}")
                room = ASK_CHARS - used - len(head) - len(body) - 80
                if past and len(past) <= room:
                    body += f"\n\nPROJECT KNOWLEDGE, earlier changes to {got['name'] or got['file']} (not the code as it is now):\n{past}"
            parts.append(head + body)
            used += len(head) + len(body)
            if got["file"] not in files:
                files.append(got["file"])
        return user + "\n\nCODE YOU ASKED FOR (you cannot ask again; write the edits now):\n" + "\n\n".join(parts), files

    def suggester(self, view):
        kb = self.kb(view)
        if self._suggester is None or self._suggester.kb is not kb:
            self._suggester = FileSuggester(kb)
        return self._suggester

    def precedents(self, view):
        kb = self.kb(view)
        if self._precedents is None or self._precedents.kb is not kb:
            self._precedents = Precedents(kb)
        return self._precedents

    @staticmethod
    def _knowledge_system(mode, known) -> str:
        return "" if not known else KNOWLEDGE_V2_SYSTEM if mode in ("kb2", "kb2-shuffled") else KNOWLEDGE_SYSTEM

    def _extra_candidates(self, view, task, text, pool, extra, info) -> list[str]:
        """extra_files more candidates, listed after the first ones and not marked in the prompt."""
        if extra == "code":
            return self.code_shortlist(view, task, len(pool) + self.extra_files)[len(pool):]
        kb = self.kb(view)
        files, info["suggested_by"] = self.suggester(view).suggest(
            text, pool, view.code, getattr(view, "arch", None), own_numbers(kb, task["number"]), self.extra_files)
        return files

    def _knowledge(self, view, task, text, paths, mode, info, where="", pool=()) -> str:
        """The PROJECT KNOWLEDGE block for these files ('' for none). What it holds about the task's own issue
        or pull request is left out in every arm: a commit that already names the issue is close to the answer."""
        if mode in (None, "none"):
            return ""
        kb = self.kb(view)
        hide = own_numbers(kb, task["number"])
        if mode == "index":
            body = index_facts(kb, text, paths, hide=hide, budget=self.knowledge_chars)
        elif mode in ("kb2", "kb2-shuffled"):
            # picking files (no `where` yet): which past changes, and what they touched. Writing: their code as well.
            writing, seed = bool(pool), f"{view.as_of}:{task['number']}"
            use = related_code(view.code, re.findall(r"\w+", where), paths, self.knowledge_chars // 4, mode != "kb2", seed) if writing else ""
            shas, past = self.precedents(view).changes(
                view, task["title"], text, pool or paths, paths, hide, self.knowledge_chars - len(use) - 100, writing, mode != "kb2", seed)
            info["sections"].append(["commit#" + s for s in shas] + (["related code"] if use else []))
            body = "\n\n".join(([f"PAST CHANGES THAT RESEMBLE THE TASK:\n{past}"] if past else []) + ([f"WHO USES THE CODE:\n{use}"] if use else []))
        else:
            wiki = getattr(view, "lessons" if mode.startswith("lessons") else "wiki", None)
            if wiki is None:      # never fall back silently: the run would report a wiki arm that had no wiki
                raise ValueError(f"knowledge={mode!r} needs the monitoring system: SandboxHost(system={{...}}), with lessons=True for the lessons")
            got = wiki.retrieve(text, paths=paths, hide=hide, budget=self.knowledge_chars,
                                section_chars=LESSON_CHARS if mode.startswith("lessons") else 900, shuffled=mode.endswith("shuffled"),
                                seed=f"{view.as_of}:{task['number']}")
            info["sections"].append([s["id"] for s in got])
            body = "\n\n".join(s["text"] for s in got)
        info["knowledge_chars"].append(len(body))
        return f"PROJECT KNOWLEDGE (written from the history up to now):\n{body}\n\n" if body else ""
