"""Notebook cells delegate to oral_coach.engine.bootstrap (shared with the headless entry).

``notebook_code_path(i)`` = source of code cell ``i`` + source of the bootstrap function(s)
that cell calls, so tests about "what the notebook does" follow the shared code path.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import nbformat

REPO_ROOT = Path(__file__).resolve().parent.parent

_STEP_FUNCS = {
    0: ("step1_detect",),
    1: ("step2_install", "coach_packages", "duplex_packages"),
    2: ("step3_cache", "build_assessor"),
    3: ("step4_launch",),
}


def notebook_code_cells() -> list[str]:
    nb = nbformat.read(str(REPO_ROOT / "oral_coach.ipynb"), as_version=4)
    return [c.source for c in nb.cells if c.cell_type == "code"]


def notebook_code_path(index: int) -> str:
    from oral_coach.engine import bootstrap, notebook

    cell = notebook_code_cells()[index]
    parts = [cell]
    entry = {0: "step1_detect", 1: "step2_install", 2: "step3_cache", 3: "launch_notebook_engine"}.get(index)
    assert entry is None or entry in cell, f"cell {index} should call {entry}"
    for name in _STEP_FUNCS.get(index, ()):
        parts.append(inspect.getsource(getattr(bootstrap, name)))
    if index == 3:
        parts.append(inspect.getsource(notebook.launch_notebook_engine))
    return "\n".join(parts)
