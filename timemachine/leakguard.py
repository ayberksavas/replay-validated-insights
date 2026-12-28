"""LeakGuard: the last check before a prompt leaves the machine (host side).

The sandbox can only build prompts from what the time machine released, but the prompt is the one thing
that goes outside, to the LLM. So the host checks every prompt against the FULL history before sending it:
it refuses a prompt that contains anything that only became visible after the step's T:
- a commit hash (10+ hex characters) that belongs to a commit after T,
- the message subject of a commit after T (25+ characters, and not also the subject of an earlier commit),
- the title of an issue or pull request opened after T (25+ characters, same rule).
Two exceptions, both decided by the host: the title of the issue an Output 3 query asks about (it opens one second
after T), and text that also appears in code the host served for a released commit (users often paste an error
message from the code into a later issue title; the code was there first).
Dates and "#N" references are reported but not blocked: code and data contain them for other reasons.
Every check is logged (see SandboxHost(prompt_log=...)) so a run can be audited afterwards.
"""
import re
from bisect import bisect_right

from .kb.events import COMMIT, ISSUE

HEX_RE = re.compile(r"\b[0-9a-f]{10,40}\b")
DATE_RE = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
MIN_TEXT = 25


class LeakGuard:
    _last = (None, None)                      # the last history and its guard, see for_events

    def __init__(self, events):
        self.sha10 = {}                       # first 10 hex chars -> earliest visibility time
        first_seen = {}                       # subject / title -> earliest visibility time
        for e in events:
            if e["kind"] == COMMIT:
                sha, vts, msg = e["row"][0], e["vts"], e["row"][4] or ""
                self.sha10[sha[:10]] = min(self.sha10.get(sha[:10], vts), vts)
                subj = msg.split("\n")[0].strip()
                if len(subj) >= MIN_TEXT:
                    first_seen[subj] = min(first_seen.get(subj, vts), vts)
            elif e["kind"] == ISSUE:
                title = (e["row"][4] or "").strip()
                if len(title) >= MIN_TEXT:
                    first_seen[title] = min(first_seen.get(title, e["vts"]), e["vts"])
        items = sorted(first_seen.items(), key=lambda kv: kv[1])
        self._texts = [t for t, _ in items]
        self._text_ts = [ts for _, ts in items]

    @classmethod
    def for_events(cls, events):
        """The guard of this history, built once. Holding `events` keeps its identity unique (an id() can be reused)."""
        if cls._last[0] is not events:
            cls._last = (events, cls(events))
        return cls._last[1]

    def scan(self, text: str, as_of: int, allow=()) -> dict:
        """-> {"blocking": [...], "info": [...]}; blocking is empty when the prompt is clean.
        allow: texts the host itself put to the predictor (the title of the issue an Output 3 query is about)."""
        blocking, info, texts = [], [], []
        for h in set(HEX_RE.findall(text)):
            vts = self.sha10.get(h[:10])
            if vts is not None and vts > as_of:
                blocking.append(f"future commit hash {h[:12]}")
        start = bisect_right(self._text_ts, as_of)          # only texts first seen after T
        for t in self._texts[start:]:
            if t in text and t not in allow:
                blocking.append(f"future commit/issue text: {t[:80]!r}")
                texts.append(t)
                if len(blocking) > 20:
                    break
        from datetime import datetime, timezone
        for y, m, d in set(DATE_RE.findall(text)):
            try:
                if datetime(int(y), int(m), int(d), tzinfo=timezone.utc).timestamp() > as_of:
                    info.append(f"date after T: {y}-{m}-{d}")
            except ValueError:
                pass
        return {"blocking": blocking, "info": info[:10], "texts": texts}
