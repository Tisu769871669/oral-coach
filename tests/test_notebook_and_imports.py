"""Validation tests for oral_coach.ipynb (nbformat + AST) and lazy module imports."""

from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path

import nbformat

REPO_ROOT = Path(__file__).resolve().parent.parent
NOTEBOOK_PATH = REPO_ROOT / "oral_coach.ipynb"
PACKAGE_DIR = REPO_ROOT / "oral_coach"

FORBIDDEN_TUNNEL_PATTERNS = (
    "ngrok",
    "cloudflared",
    "localtunnel",
    "serveo",
    "ssh -R",
)
HARDCODED_HF_TOKEN_RE = re.compile(r"hf_[A-Za-z0-9]{20,}")


def test_notebook_passes_nbformat_validation_and_ast_syntax() -> None:
    assert NOTEBOOK_PATH.exists(), "oral_coach.ipynb must exist at repo root"
    nb = nbformat.read(str(NOTEBOOK_PATH), as_version=4)
    nbformat.validate(nb)

    code_cells = [c for c in nb.cells if c.cell_type == "code"]
    assert len(code_cells) >= 4, "Notebook should have at least 4 code cells"

    for idx, cell in enumerate(code_cells):
        src = cell.source
        assert src.strip(), f"Code cell {idx} must not be empty"
        # Every code cell must be valid pure Python (no shell ! magics).
        ast.parse(src, filename=f"oral_coach.ipynb:cell_{idx}")

    # Cell 1 detects GPU and selects model config (via the shared bootstrap); last code cell
    # launches Gradio with share=True.
    from tests.notebook_paths import notebook_code_path

    first_code = notebook_code_path(0)
    assert "detect_gpu" in first_code
    assert "select_config" in first_code
    assert "configure_cache_env" in first_code

    last_code = code_cells[-1].source
    assert "launch_ui" in last_code
    assert "share=True" in last_code


def test_no_forbidden_tunnels_or_hardcoded_tokens() -> None:
    files_to_scan = list(PACKAGE_DIR.rglob("*.py")) + [NOTEBOOK_PATH]
    for file_path in files_to_scan:
        content = file_path.read_text(encoding="utf-8")
        # Ignore explanatory comments in docstrings/markdown while checking code cells & source
        assert HARDCODED_HF_TOKEN_RE.search(content) is None, f"Hardcoded HF token in {file_path}"

    nb = nbformat.read(str(NOTEBOOK_PATH), as_version=4)
    for cell in nb.cells:
        if cell.cell_type != "code":
            continue
        lowered = cell.source.lower()
        for forbidden in FORBIDDEN_TUNNEL_PATTERNS:
            assert forbidden not in lowered, f"Forbidden tunnel tool `{forbidden}` found in notebook code"


def test_all_package_modules_import_lazily_without_heavy_deps() -> None:
    py_files = sorted(PACKAGE_DIR.glob("*.py")) + sorted(PACKAGE_DIR.glob("assess/*.py")) + sorted(
        PACKAGE_DIR.glob("engine/*.py")
    )
    assert len(py_files) >= 10
    for py_file in py_files:
        # Check AST syntax of every source file explicitly.
        ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        rel = py_file.relative_to(PACKAGE_DIR).with_suffix("")
        parts = [p for p in rel.parts if p != "__init__"]
        mod_name = ".".join(["oral_coach", *parts])
        module = importlib.import_module(mod_name)
        assert module is not None
