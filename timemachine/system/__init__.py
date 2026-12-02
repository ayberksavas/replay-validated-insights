"""The monitoring system that runs inside the sandbox, next to the predictors.

- watcher.py: turns every released commit into a change record (what the commit did to the system).
- arch.py: the architecture as of T (modules, public symbols, import graph, components, cycles).
- systemic.py: system-level findings (hotspots, hidden coupling, untested churn, import cycles, ...).
- writer.py: writes and maintains the knowledge base as a cross-referenced Markdown wiki and checks
  its own output before releasing it.
Everything here sees only what the time machine released (events <= T, the code as of T, diffs of
released commits through the host).
"""
