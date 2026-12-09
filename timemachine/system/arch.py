"""Architecture as of T, from the code the host checked out in the sandbox (runs in the sandbox).

Nodes are source modules (files); each knows its component (folder / package), size, public
top-level symbols and the internal modules it imports. Test files are parsed too, but kept out of the
graph: they only record which modules some test imports. Python is parsed with `ast` (with a regex
fallback for code that does not parse); JS/TS relative imports are read with a regex. Only files the
latest CodeIndex refresh re-read are parsed again, so a step costs O(files changed since the last
step); edges are re-resolved every step (dictionary lookups only).
"""
import ast
import posixpath
import re
from collections import Counter, defaultdict

from ..kb.code import TEST_RE, DOC_RE
from .watcher import component

PY_IMPORT_RE = re.compile(r"^\s*(?:from\s+(\.*)([\w.]*)\s+import\s+([\w*, ()]+)|import\s+([\w., ]+))", re.M)
JS_IMPORT_RE = re.compile(r"""(?:import\s[^'"]*?from\s*|import\s*\(?\s*|require\(\s*|export\s[^'"]*?from\s*)['"](\.{1,2}/[^'"]+)['"]""")
PY_DEF_RE = re.compile(r"^(?:async\s+def|def|class)\s+([A-Za-z_]\w*)", re.M)
JS_DEF_RE = re.compile(r"^export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|class|const|let|var|interface|type)\s+([A-Za-z_$][\w$]*)", re.M)
JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")


def module_names(path: str) -> list[str]:
    """Dotted names a Python file can be imported as: with and without a leading src/ or lib/."""
    if not path.endswith((".py", ".pyi")):
        return []
    parts = path.rsplit(".", 1)[0].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or not all(p.isidentifier() for p in parts):
        return []
    names = [".".join(parts)]
    if parts[0] in ("src", "lib") and len(parts) > 1:
        names.append(".".join(parts[1:]))
    return names


def _is_type_checking(test) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or \
           (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _py_parse(text):
    """-> (public top-level names, [(level, module, [imported names], at_import_time)]).
    at_import_time is False for imports inside functions or under `if TYPE_CHECKING:`: they are real
    dependencies but cannot form an import cycle (that is usually why they were put there)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        imports = []
        for m in PY_IMPORT_RE.finditer(text):
            if m.group(4):
                imports += [(0, n.strip().split(" as ")[0], [], True) for n in m.group(4).split(",") if n.strip()]
            else:
                names = [n.strip().split(" as ")[0] for n in m.group(3).strip("() ").split(",") if n.strip()]
                imports.append((len(m.group(1)), m.group(2), names, True))
        return [n for n in PY_DEF_RE.findall(text) if not n.startswith("_")], imports
    public, imports = [], []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not node.name.startswith("_"):
            public.append(node.name)
    todo = [(n, True) for n in tree.body]
    while todo:
        node, eager = todo.pop()
        if isinstance(node, ast.Import):
            imports += [(0, a.name, [], eager) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            imports.append((node.level or 0, node.module or "", [a.name for a in node.names], eager))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            todo += [(c, False) for c in ast.iter_child_nodes(node)]
        elif isinstance(node, ast.If) and _is_type_checking(node.test):
            todo += [(c, False) for c in node.body] + [(c, eager) for c in node.orelse]
        else:
            todo += [(c, eager) for c in ast.iter_child_nodes(node)]
    return public, imports


class Architecture:
    def __init__(self, code):
        self.code = code                       # CodeIndex over the code as of T
        self.modules = {}                      # path -> {component, loc, public, imports, lang, test}
        self._by_name = {}                     # dotted module name -> path (Python)
        self.edges = defaultdict(set)          # source module -> internal source modules it imports
        self.eager = defaultdict(set)          # the subset imported at import time (cycles are found here)
        self.tested_by = defaultdict(set)      # source module -> test files importing it
        self.parsed = 0                        # files parsed so far (incremental at work)

    def refresh(self) -> dict:
        """Call after code.refresh(): re-parse what changed, drop what is gone, re-resolve imports."""
        changed = {p for p in self.code.last_changed if p.endswith((".py", ".pyi") + JS_EXT)}
        for p in self.code.last_removed:
            self._drop(p)
        for p in changed:
            self._drop(p)
            self._parse(p)
        if changed or self.code.last_removed:
            self._resolve()
        return {"parsed": len(changed), "removed": len(self.code.last_removed)}

    def _drop(self, p):
        m = self.modules.pop(p, None)
        if m and m["lang"] == "py":
            for n in module_names(p):
                if self._by_name.get(n) == p:
                    del self._by_name[n]

    def _parse(self, p):
        try:
            text = self.code.read(p)
        except OSError:
            return
        is_test = bool(TEST_RE.search(p))
        if DOC_RE.search(p) and not is_test:
            return
        if p.endswith((".py", ".pyi")):
            public, imports = _py_parse(text)
            lang = "py"
            for n in module_names(p):
                self._by_name[n] = p
        else:
            public, imports, lang = JS_DEF_RE.findall(text), [(-1, s, [], True) for s in JS_IMPORT_RE.findall(text)], "js"
        self.modules[p] = {"component": component(p), "loc": text.count("\n") + 1, "public": public[:200],
                           "imports": imports, "lang": lang, "test": is_test}
        self.parsed += 1

    def _target(self, p, level, mod, names):
        """Internal module paths one import statement refers to."""
        if level == -1:                                    # JS/TS relative import
            base = posixpath.normpath(posixpath.join(posixpath.dirname(p), mod))
            for cand in [base, *(base + e for e in JS_EXT), *(f"{base}/index{e}" for e in JS_EXT)]:
                if cand in self.modules:
                    return {cand}
            return set()
        if level > 0:                                      # relative: from the importing module's package
            own = next(iter(module_names(p)), "")
            pkg = own.split(".") if p.endswith("__init__.py") else own.split(".")[:-1]
            pkg = pkg[: len(pkg) - (level - 1)] if level > 1 else pkg
            mod = ".".join(pkg + ([mod] if mod else []))
        out = set()
        for n in names:                                   # "from pkg import submodule"
            if n != "*" and f"{mod}.{n}" in self._by_name:
                out.add(self._by_name[f"{mod}.{n}"])
        if not out:
            parts = mod.split(".")
            for i in range(len(parts), 0, -1):              # longest known prefix: "import a.b.c" -> a.b
                hit = self._by_name.get(".".join(parts[:i]))
                if hit:
                    out.add(hit)
                    break
        return out

    def _resolve(self):
        self.edges, self.eager, self.tested_by = defaultdict(set), defaultdict(set), defaultdict(set)
        for p, m in self.modules.items():
            for level, mod, names, at_import in m["imports"]:
                for t in self._target(p, level, mod, names):
                    if t == p or self.modules.get(t, {}).get("test"):
                        continue
                    if m["test"]:
                        self.tested_by[t].add(p)
                        continue
                    self.edges[p].add(t)
                    if at_import:
                        self.eager[p].add(t)

    # ---- queries ----
    def sources(self):
        return [p for p, m in self.modules.items() if not m["test"]]

    def fan_in(self) -> Counter:
        c = Counter()
        for p, ts in self.edges.items():
            for t in ts:
                c[t] += 1
        return c

    def components(self) -> dict:
        """component -> {files, loc, public, depends_on: Counter, used_by: Counter, tested_files}"""
        out = defaultdict(lambda: {"files": [], "loc": 0, "public": 0, "depends_on": Counter(), "used_by": Counter(),
                                   "tested_files": 0})
        for p in self.sources():
            m = self.modules[p]
            c = out[m["component"]]
            c["files"].append(p)
            c["loc"] += m["loc"]
            c["public"] += len(m["public"])
            c["tested_files"] += bool(self.tested_by.get(p))
        for p, ts in self.edges.items():
            a = self.modules[p]["component"]
            for t in ts:
                b = self.modules[t]["component"]
                if a != b:
                    out[a]["depends_on"][b] += 1
                    out[b]["used_by"][a] += 1
        return dict(out)

    def cycles(self, max_cycles=20) -> list[list[str]]:
        """Import cycles: strongly connected groups of 2+ modules over import-time edges (iterative Tarjan)."""
        g = self.eager
        index, low, on, stack, out, n = {}, {}, set(), [], [], 0
        for root in sorted(g):
            if root in index:
                continue
            work = [(root, iter(sorted(g.get(root, ()))))]
            index[root] = low[root] = n; n += 1; stack.append(root); on.add(root)
            while work:
                v, it = work[-1]
                w = next(it, None)
                if w is not None:
                    if w not in index:
                        index[w] = low[w] = n; n += 1; stack.append(w); on.add(w)
                        work.append((w, iter(sorted(g.get(w, ())))))
                    elif w in on:
                        low[v] = min(low[v], index[w])
                    continue
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[v])
                if low[v] == index[v]:
                    comp = []
                    while True:
                        x = stack.pop(); on.discard(x); comp.append(x)
                        if x == v:
                            break
                    if len(comp) > 1:
                        out.append(sorted(comp))
        return sorted(out, key=len, reverse=True)[:max_cycles]

    def imports_text_mentions(self, src: str, dst: str) -> bool:
        """Independent re-check of one edge against the source text (used by the Writer's self-check)."""
        try:
            text = self.code.read(src)
        except OSError:
            return False
        stem = dst.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if stem == "__init__" or stem == "index":
            stem = dst.rsplit("/", 2)[-2]
        return re.search(rf"\b{re.escape(stem)}\b", text) is not None

    def summary(self) -> dict:
        src = self.sources()
        return {"modules": len(src), "test_modules": len(self.modules) - len(src),
                "edges": sum(len(v) for v in self.edges.values()), "components": len({self.modules[p]["component"] for p in src}),
                "cycles": len(self.cycles()), "parsed_total": self.parsed}
