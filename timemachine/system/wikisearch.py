"""Search over the Writer's wiki: the few sections that matter for one task, as a prompt block (in the sandbox).

The wiki is far too long to send whole (python-on-whales: about 100k tokens), so its pages are cut into
sections (one commit, one issue, one finding, one part of a component page) and ranked with BM25 against the
task's words. Sections that name a candidate file get a boost, and each kind of section has a cap, so one
busy month of changes cannot fill the whole block.

shuffled=True is the placebo for "does the CONTENT of the wiki help, or just having more text?": every
section the real search picked is replaced by an unrelated one of the same kind and about the same length.
"""
import html
import re
import zlib

from ..kb.bm25 import BM25, tokenize

ANCHOR_LINE_RE = re.compile(r'^\s*<a id="([^"]+)"></a>\s*$')
MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)\s]*\)")
CAPS = {"change": 3, "issue": 3, "component": 3, "finding": 2, "bugs": 1, "lesson": 5}     # most sections of a kind per block
POOL = 40                                                                    # placebo candidates looked at


def plain(line: str) -> str:
    """Wiki markup -> prompt text: link targets only cost tokens."""
    return html.unescape(MD_LINK_RE.sub(r"\1", line)).rstrip()


def split_page(page: str, text: str) -> dict:
    """{section id: (kind, [title line, body lines...])}. The index page is an overview of the others: skipped."""
    if page.startswith("components/"):
        kind, by_anchor = "component", False
    elif page == "bugs.md":
        kind, by_anchor = "bugs", False
    elif page.startswith("changes/"):
        kind, by_anchor = "change", True
    elif page.startswith("issues/"):
        kind, by_anchor = "issue", True
    elif page.startswith("lessons/"):
        kind, by_anchor = "lesson", True
    elif page == "findings.md":
        kind, by_anchor = "finding", True
    else:
        return {}
    out, cur, title, group = {}, None, "", ""
    for raw in text.splitlines():
        if raw.startswith("# "):
            title = plain(raw[2:])
            continue
        m = ANCHOR_LINE_RE.match(raw)
        if m:
            cur = out.setdefault(f"{page}#{m.group(1)}", (kind, []))[1] if by_anchor else None
            if cur is not None and group:
                cur.append(group)
            continue
        if raw.startswith("## "):
            head = plain(raw[3:])
            group = head if by_anchor else ""
            cur = None if by_anchor else out.setdefault(f"{page}#{head}", (kind, [f"{title}: {head}"]))[1]
            continue
        line = plain(raw)
        if cur is not None and line and not re.match(r"^\|[-|\s]+\|$", line):
            cur.append(line[4:] if line.startswith("### ") else line)
    return {k: v for k, v in out.items() if len(v[1]) > (0 if by_anchor else 1)}


def mentions(text: str, numbers) -> bool:
    return any(re.search(rf"#{n}\b", text) for n in numbers)


def focus(lines, words, paths, max_chars) -> str:
    """The section cut to max_chars: its title plus the lines closest to the task, in their original order."""
    if sum(len(l) + 1 for l in lines) <= max_chars:
        return "\n".join(lines)
    score = lambda l: 3 * any(p in l for p in paths) + len(words & set(tokenize(l)))
    keep, used = {0}, len(lines[0]) + 1
    for i in sorted(range(1, len(lines)), key=lambda i: (-score(lines[i]), i)):
        if used + len(lines[i]) + 1 <= max_chars:
            keep.add(i)
            used += len(lines[i]) + 1
    return "\n".join(lines[i] for i in sorted(keep))[:max_chars]


class WikiSearch:
    def __init__(self, writer, lessons=False):
        """lessons: search only the LLM-written lessons; False = everything else. Two indexes, so that switching the
        lessons on does not change what the wiki search finds."""
        self.writer, self.lessons = writer, lessons
        self._seen, self._ids = {}, {}        # page -> text indexed last; page -> its section ids
        self.sections = {}                    # section id -> (kind, lines)
        self._bm25 = BM25()

    def refresh(self) -> int:
        """Index the pages the Writer changed since the last call. Returns how many sections were (re)indexed."""
        n = 0
        for page, text in self.writer.pages.items():
            if page.startswith("lessons/") != self.lessons or self._seen.get(page) == text:
                continue
            new = split_page(page, text)
            for sid in self._ids.get(page, set()) - set(new):
                self._bm25.remove(sid)
                del self.sections[sid]
            for sid, sec in new.items():
                if self.sections.get(sid) != sec:
                    self._bm25.remove(sid)
                    self._bm25.add(sid, tokenize("\n".join(sec[1])))
                    self.sections[sid] = sec
                    n += 1
            self._seen[page], self._ids[page] = text, set(new)
        return n

    def _usable(self, sid, hide):
        """The section's lines without anything about the hidden issue / PR numbers ([] = drop the section)."""
        kind, lines = self.sections[sid]
        if not hide or not mentions("\n".join(lines), hide):
            return lines
        if kind in ("change", "issue", "lesson"):
            return []
        kept = [l for l in lines if not mentions(l, hide)]
        return kept if len(kept) > 1 else []

    def retrieve(self, text, paths=(), hide=(), budget=6000, section_chars=900, shuffled=False, seed="", caps=None) -> list[dict]:
        """-> [{"id", "kind", "text"}], best first, at most `budget` characters in total."""
        self.refresh()
        words, paths, chosen, used, per_kind = set(tokenize(text)), list(paths), [], 0, {}
        # file names only: folder names and extensions ("src", "py") match every section of the repository
        stems = " ".join(p.rsplit("/", 1)[-1].rsplit(".", 1)[0] for p in paths)
        hits = self._bm25.search(tokenize(text + " " + stems.replace("_", " ")), 400)
        names = lambda sid: any(p in l for l in self.sections[sid][1] for p in paths)
        hits = sorted(((s * (1.5 if names(sid) else 1.0), sid) for sid, s in hits), key=lambda x: (-x[0], x[1]))
        for _, sid in hits:
            kind = self.sections[sid][0]
            if per_kind.get(kind, 0) >= (caps or CAPS).get(kind, CAPS[kind]):
                continue
            lines = self._usable(sid, hide)
            if not lines:
                continue
            body = focus(lines, words, paths, section_chars)
            if used + len(body) > budget:
                continue
            chosen.append({"id": sid, "kind": kind, "text": body})
            used += len(body)
            per_kind[kind] = per_kind.get(kind, 0) + 1
        return self._placebo(chosen, paths, hide, seed) if shuffled else chosen

    def _placebo(self, chosen, paths, hide, seed):
        taken, out = {c["id"] for c in chosen}, []
        for c in chosen:
            # a fixed pseudo-random order per task, so a rerun sends the same prompt (and hits the response cache)
            order = sorted((s for s in self.sections if s not in taken),
                           key=lambda s: (self.sections[s][0] != c["kind"], zlib.crc32(f"{seed}|{c['id']}|{s}".encode())))
            best = None
            for sid in order[:POOL]:
                lines = self._usable(sid, hide)
                if not lines:
                    continue
                body = focus(lines, set(), (), max(len(c["text"]), len(lines[0])))
                rank = (self.sections[sid][0] != c["kind"], any(p in body for p in paths), abs(len(body) - len(c["text"])))
                if best is None or rank < best[0]:
                    best = (rank, sid, body)
            if best:
                taken.add(best[1])
                out.append({"id": best[1], "kind": self.sections[best[1]][0], "text": best[2]})
        return out
