"""SystemMonitor: Watcher -> architecture -> systemic findings -> Writer, once per time-machine step.

Lives in the sandbox worker next to the predictor and reads the same state (the step's events, the
KnowledgeBase, the code as of T, the insight memory). Nothing about the future exists here: the
oracle never enters the sandbox, so findings are written without knowing which bugs will come.
"""
import os
import time

from .arch import Architecture
from .lessons import LessonWriter
from .systemic import SystemicDetector
from .watcher import Watcher
from .writer import Writer


class SystemMonitor:
    def __init__(self, root, code, title="repository", detail_days=365, write_disk=True, detector=None, lessons=False):
        self.watcher = Watcher(detail_days=detail_days)
        self.code = code
        self.arch = None
        self.detector = SystemicDetector(**(detector or {}))
        self.writer = Writer(root if write_disk else None, title=title)
        self.lessons = LessonWriter() if lessons else None      # the Writer's LLM agent: costs tokens, so only on request
        self.timings = {"watcher": 0.0, "arch": 0.0, "detector": 0.0, "writer": 0.0}

    def step(self, view, events, kb, memory, as_of) -> dict:
        t = time.perf_counter()
        new = self.watcher.observe(view, events, kb, as_of)
        t1 = time.perf_counter()
        arch_info = None
        if os.path.isdir(self.code.root):
            self.code.refresh()
            if self.arch is None:
                self.arch = Architecture(self.code)
                self.code.last_changed = set(self.code.files(source_only=False))   # first parse: everything
            arch_info = self.arch.refresh()
        t2 = time.perf_counter()
        delta = self.detector.run(kb, self.watcher, self.arch, as_of)
        t3 = time.perf_counter()
        if self.lessons is not None:
            self.lessons.step(view, kb)
        wr = self.writer.update(kb, self.watcher, self.arch, self.detector, memory, as_of, new, delta,
                                lessons=self.lessons.lessons if self.lessons is not None else None)
        t4 = time.perf_counter()
        for k, a, b in (("watcher", t, t1), ("arch", t1, t2), ("detector", t2, t3), ("writer", t3, t4)):
            self.timings[k] += b - a
        return {"new_records": len(new), "arch": arch_info, "findings": {
                    "new": [self._compact(f) for f in delta["new"]], "resolved": [f["id"] for f in delta["resolved"]],
                    "open": [self._compact(f) for f in delta["open"]]},
                "writer": wr, "seconds": round(t4 - t, 3)}

    @staticmethod
    def _compact(f):
        return {"id": f["id"], "kind": f["kind"], "scope": f["scope"], "claim": f["claim"], "first_seen": f["first_seen"],
                "severity": f["severity"], "evidence": f["evidence"]["commits"]}

    def summary(self) -> dict:
        return {"watcher": self.watcher.summary(), "arch": self.arch.summary() if self.arch else None,
                "findings": self.detector.summary(), "writer": {"pages": len(self.writer.pages), "steps": self.writer.steps,
                                                                **dict(self.writer.stats)},
                "lessons": self.lessons.summary() if self.lessons is not None else None,
                "seconds": {k: round(v, 2) for k, v in self.timings.items()}}
