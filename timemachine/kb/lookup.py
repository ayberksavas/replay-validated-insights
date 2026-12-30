"""Finds a function, class or constant in the code as of T, for a request of the model (runs in the sandbox)."""
import re

from .code import is_source

MAX_LINES = 150         # a longer definition is shown as its signature lines and its start


def definitions(text: str, name: str) -> list:
    """[(first line, last line)] (0-based, last excluded) of every definition of `name`. The end is where the
    indentation comes back to that of the definition, so it works for Python and for most bracket languages."""
    if name not in text:
        return []
    rx = re.compile(rf"^(\s*)(?:(?:export|default|public|private|protected|static|async)\s+)*(?:def|class|func|function|fn|interface|struct)\s+{re.escape(name)}\b"
                    rf"|^(){re.escape(name)}\s*(?::[^=]+)?=(?!=)")
    lines, out = text.splitlines(), []
    for i, line in enumerate(lines):
        m = rx.match(line)
        if not m:
            continue
        indent, start, end = len(m.group(1) or ""), i, i + 1
        while start and re.match(rf"\s{{{indent}}}@\w", lines[start - 1]):     # decorators
            start -= 1
        while end < len(lines):
            l = lines[end]
            if l.strip() and len(l) - len(l.lstrip()) <= indent:
                if not re.match(r"\s*[)\]}]", l):
                    break
                end += 1
                if not re.search(r"[:{(,]\s*$", l):       # a closing bracket that ends the definition itself
                    break
                continue
            end += 1
        while end > i + 1 and not lines[end - 1].strip():
            end -= 1
        out.append((start, end))
    return out


def signatures(lines) -> list:
    return [l.rstrip() for l in lines if re.match(r"\s*(?:async\s+def|def|class|func|function|fn)\s+\w", l)]


def find(code, name="", path="", prefer=(), max_lines=MAX_LINES) -> dict | None:
    """-> {"file", "name", "text"} or None. name: `f`, `C` or `C.f`; path: where to look (any file when it is empty)."""
    parts = [p for p in re.findall(r"\w+", name or "") if p]
    if path and not code.exists(path):
        path = next((p for p in code.files() if p.endswith("/" + path.lstrip("./"))), "")
        if not path and not parts:
            return None
    if not parts:
        if not path:
            return None
        lines = code.read(path).splitlines()
        body = lines if len(lines) <= max_lines * 2 else signatures(lines) or lines[:max_lines]
        return {"file": path, "name": "", "text": "\n".join(body)}
    # the file that was named, then the files already in play, then the rest of the source, then the tests
    order = dict.fromkeys(([path] if path else []) + [p for p in prefer if code.exists(p)] + code.files()
                          + [p for p in code.files(source_only=False) if not is_source(p)])
    for p in order:
        text = code.read(p)
        found = definitions(text, parts[-1])
        if not found:
            continue
        if len(parts) > 1:              # C.f: the f inside C, when there is one
            inside = [d for c in definitions(text, parts[-2]) for d in found if c[0] <= d[0] < c[1]]
            if not inside and p != path:
                continue
            found = inside or found
        lines, shown = text.splitlines(), []
        for a, b in found[-2:]:         # of several (overloads), the last ones hold the code
            body = lines[a:b]
            if len(body) > max_lines:
                body = body[:max_lines // 2] + ["..."] + signatures(body[max_lines // 2:])[:60]
            shown.append("\n".join(body))
        return {"file": p, "name": parts[-1], "text": "\n...\n".join(shown)}
    return None
