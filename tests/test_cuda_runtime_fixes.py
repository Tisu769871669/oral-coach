"""Stale-torch / cu12 runtime fixes from the 97fc797 Colab re-test (libcublas.so.12 not found)."""

from __future__ import annotations

import ast
import builtins
import sys
from pathlib import Path
from types import SimpleNamespace

import nbformat
import pytest

from oral_coach import install
from oral_coach.gpu_config import GPUTier, detect_gpu, parse_nvidia_smi_gpu, select_config
from oral_coach.paths import resolve_storage_paths
from oral_coach.stt import FasterWhisperSTT, find_cuda12_libraries, preload_cuda12_libraries

REPO_ROOT = Path(__file__).resolve().parent.parent


# ===================================================== 1. detect_gpu without torch


class _NoTorch:
    """Context manager making ``import torch`` fail loudly (proves it is never attempted)."""

    def __enter__(self):
        self._real = builtins.__import__
        self.attempts = 0

        def guarded(name, *args, **kwargs):
            if name == "torch" or name.startswith("torch."):
                self.attempts += 1
                raise AssertionError("detect_gpu must not import torch when nvidia-smi exists")
            return self._real(name, *args, **kwargs)

        builtins.__import__ = guarded
        return self

    def __exit__(self, *exc):
        builtins.__import__ = self._real
        return False


def test_detect_gpu_uses_nvidia_smi_and_never_imports_torch() -> None:
    calls: list[list[str]] = []

    def run(cmd: list[str]) -> tuple[int, str]:
        calls.append(cmd)
        return 0, "NVIDIA L4, 23034, 8.9\n"

    with _NoTorch() as guard:
        info = detect_gpu(which=lambda name: "/usr/bin/nvidia-smi", run=run)
    assert guard.attempts == 0
    assert info.name == "NVIDIA L4" and info.tier == GPUTier.L4
    assert info.vram_gb == 22.5 and info.compute_capability == (8, 9)
    assert "--query-gpu=name,memory.total,compute_cap" in calls[0]


def test_detect_gpu_falls_back_to_query_without_compute_cap() -> None:
    def run(cmd: list[str]) -> tuple[int, str]:
        if "compute_cap" in cmd[1]:
            return 2, "Field \"compute_cap\" is not a valid field to query."
        return 0, "Tesla T4, 15360\n"

    with _NoTorch():
        info = detect_gpu(which=lambda name: "/usr/bin/nvidia-smi", run=run)
    assert info.tier == GPUTier.T4 and info.vram_gb == 15.0 and info.compute_capability is None


def test_detect_gpu_nvidia_smi_failure_does_not_import_torch() -> None:
    with _NoTorch() as guard:
        info = detect_gpu(which=lambda name: "/usr/bin/nvidia-smi", run=lambda cmd: (9, ""))
    assert guard.attempts == 0 and info.tier == GPUTier.CPU


def test_detect_gpu_without_nvidia_smi_falls_back_to_torch(monkeypatch: pytest.MonkeyPatch) -> None:
    props = SimpleNamespace(name="NVIDIA A100-SXM4-40GB", total_memory=40 * 1024**3, major=8, minor=0)
    fake_torch = SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: True, get_device_properties=lambda i: props)
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    info = detect_gpu(which=lambda name: None, run=lambda cmd: (_ for _ in ()).throw(AssertionError))
    assert info.tier == GPUTier.A100 and info.compute_capability == (8, 0)


def test_parse_nvidia_smi_gpu_edge_cases() -> None:
    assert parse_nvidia_smi_gpu("") is None
    assert parse_nvidia_smi_gpu("garbage") is None
    assert parse_nvidia_smi_gpu("NVIDIA H100 80GB HBM3, 81559, 9.0").tier == GPUTier.H100


def test_notebook_cell1_does_not_import_torch() -> None:
    nb = nbformat.read(str(REPO_ROOT / "oral_coach.ipynb"), as_version=4)
    cell1 = [c for c in nb.cells if c.cell_type == "code"][0].source
    tree = ast.parse(cell1)
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [SimpleNamespace(name=node.module or "")])
    }
    assert "torch" not in imported
    # The modules cell 1 imports must not pull torch in at import time either.
    for module in ("gpu_config", "paths", "engine/bootstrap", "engine/config"):
        src = (REPO_ROOT / "oral_coach" / f"{module}.py").read_text(encoding="utf-8")
        top_level = [n for n in ast.parse(src).body if isinstance(n, (ast.Import, ast.ImportFrom))]
        assert not any(
            (getattr(n, "module", None) or "").startswith("torch")
            or any(a.name.startswith("torch") for a in n.names)
            for n in top_level
        )


# ===================================================== 2. cu12 library preload


def _fake_site(tmp_path: Path) -> Path:
    site = tmp_path / "site-packages"
    cublas = site / "nvidia" / "cublas" / "lib"
    cudnn = site / "nvidia" / "cudnn" / "lib"
    cublas.mkdir(parents=True)
    cudnn.mkdir(parents=True)
    for name in ("libcublas.so.12", "libcublasLt.so.12", "libnvblas.so.12"):
        (cublas / name).write_bytes(b"\x7fELF")
    for name in ("libcudnn.so.9", "libcudnn_ops.so.9", "libcudnn_cnn.so.9", "libcudnn_graph.so.9"):
        (cudnn / name).write_bytes(b"\x7fELF")
    return site


def test_find_cuda12_libraries_order(tmp_path: Path) -> None:
    site = _fake_site(tmp_path)
    names = [p.name for p in find_cuda12_libraries([tmp_path / "empty", site])]
    assert names[:3] == ["libcublasLt.so.12", "libcublas.so.12", "libcudnn.so.9"]
    assert "libnvblas.so.12" not in names
    assert {"libcudnn_ops.so.9", "libcudnn_cnn.so.9", "libcudnn_graph.so.9"} <= set(names)
    assert find_cuda12_libraries([tmp_path / "nothing"]) == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux-only dlopen path")
def test_preload_uses_loader_and_retries_dependents(tmp_path: Path) -> None:
    site = _fake_site(tmp_path)
    loaded_names: list[str] = []

    def loader(path: str) -> object:
        name = Path(path).name
        # cudnn_cnn needs cudnn_ops first: fail until ops is loaded (resolved on a later pass).
        if name == "libcudnn_cnn.so.9" and "libcudnn_ops.so.9" not in loaded_names:
            raise OSError("undefined symbol")
        loaded_names.append(name)
        return object()

    loaded = preload_cuda12_libraries([site], loader=loader)
    assert [Path(p).name for p in loaded][:2] == ["libcublasLt.so.12", "libcublas.so.12"]
    assert "libcudnn_cnn.so.9" in loaded_names


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux-only dlopen path")
def test_preload_real_ctypes_tolerates_non_libraries(tmp_path: Path) -> None:
    # Our fake files are not real ELF libraries: real ctypes must fail softly, not raise.
    assert preload_cuda12_libraries([_fake_site(tmp_path)]) == []


def test_stt_load_preloads_before_importing_faster_whisper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from oral_coach import stt as stt_mod

    order: list[str] = []
    monkeypatch.setattr(stt_mod, "preload_cuda12_libraries", lambda: order.append("preload") or ["x.so"])

    class FakeWhisperModel:
        def __init__(self, *args, **kwargs) -> None:
            order.append("WhisperModel")

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "faster_whisper":
            order.append("import faster_whisper")
            return SimpleNamespace(WhisperModel=FakeWhisperModel)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    cfg = select_config(parse_nvidia_smi_gpu("NVIDIA L4, 23034, 8.9"))
    stt = FasterWhisperSTT(cfg.stt, resolve_storage_paths(root_override=tmp_path))
    monkeypatch.setattr(stt, "ensure_downloaded", lambda: str(tmp_path))
    stt.load()
    assert order == ["preload", "import faster_whisper", "WhisperModel"]
    assert stt.preloaded_libraries == ["x.so"]


# ===================================================== 3. cu12 runtime for T4 Coach-only


def test_cuda12_runtime_packages_and_notebook_wiring() -> None:
    assert any(p.startswith("nvidia-cublas-cu12") for p in install.CUDA12_RUNTIME_PACKAGES)
    assert any(p.startswith("nvidia-cudnn-cu12") for p in install.CUDA12_RUNTIME_PACKAGES)
    from tests.notebook_paths import notebook_code_path

    cell2 = notebook_code_path(1)
    assert "CUDA12_RUNTIME_PACKAGES" in cell2
    assert "not config.duplex.enabled" in cell2


def test_t4_config_has_duplex_disabled_so_cu12_runtime_gets_installed() -> None:
    t4 = select_config(parse_nvidia_smi_gpu("Tesla T4, 15360, 7.5"))
    assert t4.duplex.enabled is False and t4.stt.device == "cuda"


# ===================================================== 4. stale in-memory torch warning


def test_find_stale_imported_packages() -> None:
    modules = {
        "torch": SimpleNamespace(__version__="2.14.1+cu130"),
        "numpy": SimpleNamespace(__version__="2.2.6"),
        "gradio": SimpleNamespace(__version__="5.50.0"),
    }
    disk = {"torch": "2.9.1+cu128", "numpy": "2.2.6", "gradio": "5.50.0", "huggingface-hub": "0.36.2"}
    stale = install.find_stale_imported_packages(modules=modules, installed_version=disk.__getitem__)
    assert stale == [("torch", "2.14.1+cu130", "2.9.1+cu128")]

    msg = install.restart_warning(stale)
    assert "请重启运行时后从第 1 格重跑" in msg and "2.14.1+cu130" in msg and "2.9.1+cu128" in msg
    assert install.restart_warning([]) == ""


def test_stale_check_ignores_not_imported_or_unknown() -> None:
    def missing(dist: str) -> str:
        raise LookupError(dist)

    assert install.find_stale_imported_packages(modules={}, installed_version=lambda d: "1") == []
    assert install.find_stale_imported_packages(
        modules={"torch": SimpleNamespace(__version__="2.9.1")}, installed_version=missing
    ) == []


def test_stale_check_real_environment_is_consistent() -> None:
    # In this test process nothing was pip-replaced, so numpy must not be reported stale.
    assert all(name != "numpy" for name, *_ in install.find_stale_imported_packages())


def test_notebook_cell2_prints_restart_warning() -> None:
    nb = nbformat.read(str(REPO_ROOT / "oral_coach.ipynb"), as_version=4)
    cell2 = [c for c in nb.cells if c.cell_type == "code"][1].source
    assert cell2.rstrip().endswith("print(restart_warning(_stale))")
    from tests.notebook_paths import notebook_code_path

    assert "find_stale_imported_packages" in notebook_code_path(1)


def test_stale_check_ignores_missing_local_version_label() -> None:
    torch_mod = {"torch": SimpleNamespace(__version__="2.9.1+cu128")}
    # dist-info without "+cu128" is the same wheel (Colab after a kernel restart)
    assert install.find_stale_imported_packages(modules=torch_mod, installed_version=lambda d: "2.9.1") == []
    assert install.find_stale_imported_packages(
        modules={"torch": SimpleNamespace(__version__="2.9.1")}, installed_version=lambda d: "2.9.1+cu128"
    ) == []
    # a different CUDA build of the same release, or another release, is still stale
    assert install.find_stale_imported_packages(modules=torch_mod, installed_version=lambda d: "2.9.1+cu130") == [
        ("torch", "2.9.1+cu128", "2.9.1+cu130")
    ]
    assert install.find_stale_imported_packages(modules=torch_mod, installed_version=lambda d: "2.10.0") == [
        ("torch", "2.9.1+cu128", "2.10.0")
    ]
