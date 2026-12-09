"""The monitoring system: Watcher change records, architecture, systemic findings, the Writer's wiki and
its self-check, all run inside the sandbox; nothing after T may reach the records or the wiki."""
import os
import re
import tempfile

from conftest import ts
from timemachine.groundtruth import DAY
from timemachine.kb.code import CodeIndex
from timemachine.store import connect
from timemachine.system.arch import Architecture
from timemachine.system.systemic import SystemicDetector
from timemachine.system.watcher import Watcher, parse_diff, path_kind, component, _deps
from timemachine.watch import watch

DIFF = """diff --git a/src/pkg/core.py b/src/pkg/core.py
index 1..2 100644
--- a/src/pkg/core.py
+++ b/src/pkg/core.py
@@ -1,6 +1,9 @@ import os
-def run(a, b):
+def run(a, b, c=None):
     return a + b
-def old_helper():
-    pass
+def new_helper():
+    pass
+class Engine:
+    def start(self):
+        pass
@@ -20,3 +23,3 @@ def parse(text):
-    return text.split()
+    return text.split(",")
diff --git a/requirements.txt b/requirements.txt
--- a/requirements.txt
+++ b/requirements.txt
@@ -1,2 +1,2 @@
-requests>=2.0
+requests>=2.31
 click
"""


def test_parse_diff_symbols_and_deps():
    p = parse_diff(DIFF)
    core = p["src/pkg/core.py"]
    assert set(core["added_defs"]) == {"run", "new_helper", "Engine"}           # top level only (not Engine.start)
    assert set(core["removed_defs"]) == {"run", "old_helper"}
    assert {"parse", "start"} <= core["touched"]
    assert _deps("requirements.txt", p["requirements.txt"]["plus"]) == ["requests>=2.31"]
    assert _deps("requirements.txt", p["requirements.txt"]["minus"]) == ["requests>=2.0"]
    assert _deps("pyproject.toml", ['    "pydantic>=2,<3",', '    "py3.12",', 'name = "x"']) == ["pydantic>=2,<3"]


def test_path_kind_and_component():
    assert [path_kind(p) for p in ("src/a.py", "tests/test_a.py", "docs/x.md", "pyproject.toml", ".github/workflows/ci.yml",
                                    "setup.cfg", "conf/app.yaml")] == ["code", "test", "doc", "dep", "ci", "dep", "config"]
    assert component("src/click/core.py") == "click" and component("a.py") == "(root)" and component("lib/x/y/z.js") == "x/y"


def _write(root, files):
    for p, body in files.items():
        full = os.path.join(root, *p.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(body)


def test_architecture_imports_cycles_tests_incremental():
    d = tempfile.mkdtemp()
    _write(d, {"src/pkg/__init__.py": "from .a import A\n",
               "src/pkg/a.py": "from . import b\nclass A: pass\ndef _private(): pass\n",
               "src/pkg/b.py": "from pkg.a import A\ndef helper(): pass\n",
               "src/pkg/c.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from pkg.d import D\ndef f():\n    import pkg.d\n",
               "src/pkg/d.py": "from pkg import c\nclass D: pass\n",
               "src/pkg/sub/e.py": "from ..a import A\n",
               "web/app.ts": "import { x } from './util'\n", "web/util.ts": "export function x() {}\n",
               "tests/test_b.py": "from pkg.b import helper\n"})
    code = CodeIndex(d); code.refresh()
    arch = Architecture(code); arch.refresh()
    assert arch.edges["src/pkg/a.py"] == {"src/pkg/b.py"} and arch.edges["src/pkg/b.py"] == {"src/pkg/a.py"}
    assert arch.edges["src/pkg/sub/e.py"] == {"src/pkg/a.py"}
    assert arch.edges["web/app.ts"] == {"web/util.ts"}
    assert arch.modules["src/pkg/a.py"]["public"] == ["A"]
    assert arch.tested_by["src/pkg/b.py"] == {"tests/test_b.py"}
    cycles = arch.cycles()
    assert ["src/pkg/a.py", "src/pkg/b.py"] in cycles
    assert not any("src/pkg/c.py" in c for c in cycles)          # c -> d only inside a function / TYPE_CHECKING
    assert arch.components()["pkg/sub"]["depends_on"]["pkg"] == 1
    # incremental: break the cycle; only the changed file is parsed again
    before = arch.parsed
    _write(d, {"src/pkg/a.py": "class A: pass\n" + "# longer now\n" * 3})
    code.refresh(); arch.refresh()
    assert arch.parsed == before + 1 and not any("src/pkg/a.py" in c for c in arch.cycles())


def _rec(sha, t, author, files, fix=False, api=()):
    kinds = {}
    for p in files:
        kinds[path_kind(p)] = kinds.get(path_kind(p), 0) + 1
    return {"sha": sha, "ts": t, "author": author, "subject": sha, "is_fix": fix, "refs": [], "kinds": kinds,
            "files": [{"path": p, "kind": path_kind(p), "added": 1, "deleted": 1} for p in files],
            "components": sorted({component(p) for p in files if path_kind(p) == "code"}),
            "symbols": {"added": [], "removed": [], "modified": []}, "api": list(api), "deps": {"added": [], "removed": []}}


def test_systemic_detectors_open_and_resolve():
    w = Watcher()
    t0 = ts("2021-01-01T00:00:00Z")
    recs = []
    for i in range(12):   # pkg/core: many fixes, one author, no tests, always changed with cfg/loader.py
        recs.append(_rec(f"s{i:02d}", t0 + i * 5 * DAY, "ann", ["src/pkg/core.py", "src/cfg/loader.py"], fix=i % 2 == 0,
                         api=[{"symbol": "src/pkg/core.py::run", "change": "signature"}] if i < 4 else []))
    for r in recs:
        w.records[r["sha"]] = r; w.order.append(r["sha"])
        for c in r["components"]:
            w.by_component[c].append(r["sha"])
    det = SystemicDetector()
    T = t0 + 70 * DAY
    out = det.run(None, w, None, T)
    kinds = {f["kind"] for f in out["new"]}
    assert {"fix_hotspot", "hidden_coupling", "untested_churn", "knowledge_silo", "api_churn"} <= kinds
    coupling = next(f for f in out["new"] if f["kind"] == "hidden_coupling")
    assert set(coupling["scope"]) == {"src/pkg/core.py", "src/cfg/loader.py"}
    # a year later nothing happened: the windowed findings resolve
    out2 = det.run(None, w, None, T + 400 * DAY)
    assert not out2["open"] and {f["id"] for f in out2["resolved"]} == {f["id"] for f in out["new"]}


def test_watch_in_sandbox_wiki_never_cites_the_future(history):
    db, repo = history
    times = list(range(ts("2020-03-01T00:00:00Z"), ts("2020-12-15T00:00:00Z"), 90 * DAY))
    wiki = tempfile.mkdtemp()
    res = watch(db, repo, times, window_days=60, title="history", wiki_dir=wiki)
    c = connect(db)
    for st in res["steps"]:
        assert st["writer"]["check"]["ok"], st["writer"]["check"]
        visible = c.execute("SELECT COUNT(*) FROM commits WHERE ts<=?", (st["T"],)).fetchone()[0]
        released = sum(s["new_records"] for s in res["steps"] if s["T"] <= st["T"])
        assert released == visible                          # one change record per released commit, none later
    assert res["writer_checks"]["passed"] == len(times)
    assert res["sandbox"]["host_requests"].get("blocked_requests", 0) == 0
    pages = [os.path.join(r, f) for r, _, fs in os.walk(wiki) for f in fs]
    assert os.path.exists(os.path.join(wiki, "index.md")) and any("components" in p for p in pages)
    last = times[-1]
    future = {r[0][:7] for r in c.execute("SELECT sha FROM commits WHERE ts>?", (last,))}
    text = "".join(open(p, encoding="utf-8").read() for p in pages)
    assert future and not any(f"`{s}`" in text for s in future)     # no future commit anywhere in the wiki
    assert re.search(r"Fix crash in feature", text)                  # past fixes are there


def test_writer_check_catches_and_repairs_a_broken_page(history):
    """In-process monitor over a TimeView: corrupt a component page, the check names it, a repair fixes it."""
    from timemachine.kb import KnowledgeBase
    from timemachine.kb.events import events_from_db
    from timemachine.kb.memory import InsightMemory
    from timemachine.snapshot import export_snapshot
    from timemachine.system.monitor import SystemMonitor
    from timemachine.view import TimeView
    db, repo = history
    T = ts("2020-08-01T00:00:00Z")
    view = TimeView(db, repo, T)
    code_dir = os.path.join(tempfile.mkdtemp(), "code")
    export_snapshot(repo, T, code_dir)
    mon = SystemMonitor(None, CodeIndex(code_dir), title="h", write_disk=False)
    kb = KnowledgeBase(view)
    out = mon.step(view, events_from_db(view.db), kb, InsightMemory(), T)
    assert out["writer"]["check"]["ok"] and out["new_records"] > 0
    w = mon.writer
    page = next(p for p in w.pages if p.startswith("components/"))
    w.pages[page] += "\n[stale](../changes/1999-01.md#c-deadbeef00)\n"
    chk = w.check()
    assert not chk["ok"] and chk["pages_with_errors"] == [page]
    assert w._repair(chk["pages_with_errors"]) == [page] and w.check()["ok"]
    # the in-sandbox check also refuses citations of commits it cannot see
    w.cites["bugs.md"]["commits"].add("f" * 40)
    assert w.check()["not_visible"] == ["bugs.md: commit ffffffffff"]
