"""Colab dependency install helpers (stdlib only; used by notebook cell 2).

llama-cpp-python: PyPI only ships an sdist, and it is often *newer* than the newest
prebuilt CUDA wheel on https://abetlen.github.io/llama-cpp-python/whl/<cuXXX>/ (seen on
Colab: PyPI 0.3.38 sdist vs index 0.3.37 wheels). With a plain ``--extra-index-url`` pip
then picks the sdist and compiles for > 4.5 minutes -- and without ``GGML_CUDA=on``
the result is a CPU-only build. So we:

1. detect the system CUDA version (Colab 2026: CUDA 13.0, no libcudart.so.12);
2. pick the matching abetlen wheel index (13.x -> cu130, 12.x -> cu12x);
3. install with ``--only-binary=llama-cpp-python`` so pip can never fall back to an sdist;
4. assert ``llama_cpp.llama_supports_gpu_offload()`` afterwards.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Sequence

LLAMA_CPP_WHEEL_BASE = "https://abetlen.github.io/llama-cpp-python/whl"
LLAMA_CPP_REQUIREMENT = "llama-cpp-python>=0.3.16"
# CUDA wheel flavours published on the abetlen index (newest first per major).
KNOWN_CUDA_WHEEL_TAGS = ("cu130", "cu125", "cu124", "cu123", "cu122", "cu121")

_CUDA_RE = re.compile(r"CUDA Version:\s*(\d+)\.(\d+)")
_NVCC_RE = re.compile(r"release\s+(\d+)\.(\d+)")


class LlamaCppInstallError(RuntimeError):
    """llama-cpp-python could not be installed as a GPU build."""


def parse_cuda_version(text: str) -> tuple[int, int] | None:
    """Parse ``nvidia-smi`` ("CUDA Version: 13.0"), ``nvcc --version`` or version.json text."""
    if not text:
        return None
    for regex in (_CUDA_RE, _NVCC_RE):
        match = regex.search(text)
        if match:
            return int(match.group(1)), int(match.group(2))
    try:
        data = json.loads(text)
        version = str(data.get("cuda", {}).get("version", ""))
        major, minor = version.split(".")[:2]
        return int(major), int(minor)
    except Exception:
        return None


def detect_system_cuda_version(
    run: Callable[[Sequence[str]], str] | None = None,
    cuda_root: str | Path = "/usr/local/cuda",
) -> tuple[int, int] | None:
    """Best-effort CUDA version: nvidia-smi (driver/toolkit), nvcc, then version.json."""

    def _run(cmd: Sequence[str]) -> str:
        if shutil.which(cmd[0]) is None:
            return ""
        try:
            proc = subprocess.run(list(cmd), capture_output=True, text=True, timeout=20)
        except Exception:
            return ""
        return (proc.stdout or "") + (proc.stderr or "")

    runner = run or _run
    nvcc = str(Path(cuda_root) / "bin" / "nvcc")
    for cmd in (["nvidia-smi"], [nvcc, "--version"], ["nvcc", "--version"]):
        version = parse_cuda_version(runner(cmd))
        if version:
            return version
    version_json = Path(cuda_root) / "version.json"
    if version_json.is_file():
        return parse_cuda_version(version_json.read_text(encoding="utf-8"))
    return None


def llama_cpp_wheel_tags(cuda_version: tuple[int, int] | None) -> list[str]:
    """Candidate abetlen wheel tags, best first. Empty list = no CUDA build (CPU)."""
    if cuda_version is None:
        return []
    major, minor = cuda_version
    if major >= 13:
        return ["cu130"]
    if major == 12:
        # A wheel built for 12.x needs libcudart.so.12 >= its minor; never pick a newer minor.
        best = min(max(minor, 1), 5)
        return [f"cu12{m}" for m in range(best, 0, -1)]
    return []


def llama_cpp_pip_command(
    tag: str,
    *,
    python: str | None = None,
    requirement: str = LLAMA_CPP_REQUIREMENT,
) -> list[str]:
    """pip command that installs *only* a prebuilt wheel from the ``tag`` index."""
    return [
        python or sys.executable,
        "-m",
        "pip",
        "install",
        "-q",
        "--prefer-binary",
        "--only-binary=llama-cpp-python",
        "--extra-index-url",
        f"{LLAMA_CPP_WHEEL_BASE}/{tag}",
        requirement,
    ]


def _pip_resources(pid: int | None) -> str:
    """Best-effort numeric samples only. Never log the environment or process command lines."""
    values = []
    for label, path in (("free_mib", "."), ("tmp_free_mib", "/tmp")):
        try:
            values.append(f"{label}={shutil.disk_usage(path).free // (1024 ** 2)}")
        except OSError:
            pass
    fields = [
        ("available_kib", "/proc/meminfo", "MemAvailable:"),
        ("cgroup_bytes", "/sys/fs/cgroup/memory.current", ""),
        ("limit_bytes", "/sys/fs/cgroup/memory.max", ""),
        ("oom_kill", "/sys/fs/cgroup/memory.events", "oom_kill "),
    ]
    if pid is not None:
        fields.append(("pip_rss_kib", f"/proc/{pid}/status", "VmRSS:"))
    for label, path, key in fields:
        try:
            for line in Path(path).read_text().splitlines():
                if line.startswith(key):
                    values.append(f"{label}={int(line[len(key):].split()[0])}")
                    break
        except (OSError, ValueError, IndexError):
            pass  # optional Linux counters, unlimited cgroup, or a process that just exited
    return " ".join(values)


def _run_llama_pip(cmd: list[str], *, interval: float = 10) -> int:
    """Keep pip's existing output and return code, but make a quiet install observable."""
    start = time.monotonic()
    print(f"[llama-pip] start python={sys.version.split()[0]} {_pip_resources(None)}", flush=True)
    with subprocess.Popen(cmd) as proc:
        try:
            while True:
                try:
                    rc = proc.wait(timeout=interval)
                    break
                except subprocess.TimeoutExpired:
                    print(f"[llama-pip] elapsed_s={time.monotonic() - start:.1f} {_pip_resources(proc.pid)}",
                          flush=True)
        except BaseException:
            proc.kill()
            raise
    print(f"[llama-pip] rc={rc} elapsed_s={time.monotonic() - start:.1f} {_pip_resources(None)}", flush=True)
    return rc


def install_llama_cpp_python(
    *,
    gpu_expected: bool,
    run: Callable[[list[str]], int] | None = None,
    cuda_version: tuple[int, int] | None = None,
    python: str | None = None,
) -> str:
    """Install a prebuilt llama-cpp-python wheel matching the system CUDA. Returns the tag."""

    runner = run or _run_llama_pip
    if not gpu_expected:
        if runner(llama_cpp_pip_command("cpu", python=python)) == 0:
            return "cpu"
        raise LlamaCppInstallError("CPU 版 llama-cpp-python 预编译 wheel 安装失败，请检查网络后重跑第 2 格。")

    version = cuda_version if cuda_version is not None else detect_system_cuda_version()
    tags = llama_cpp_wheel_tags(version)
    if not tags:
        raise LlamaCppInstallError(
            f"检测到的系统 CUDA 版本为 {version or '未知'}，没有匹配的 llama-cpp-python 预编译 CUDA wheel "
            "（支持 CUDA 12.1–12.5+ 与 13.x）。请确认运行时类型选择了 GPU，或改用 CPU 运行时。"
        )
    print(f"ℹ️ 系统 CUDA {version[0]}.{version[1]} -> 使用预编译 wheel 索引 {', '.join(tags)}（禁止源码编译）")
    for tag in tags:
        if runner(llama_cpp_pip_command(tag, python=python)) == 0:
            return tag
    raise LlamaCppInstallError(
        f"在 {LLAMA_CPP_WHEEL_BASE}/{{{','.join(tags)}}} 上没有找到可用的 llama-cpp-python 预编译 wheel。\n"
        "已禁止回退到源码编译（Colab 上需 >4.5 分钟且默认编出 CPU 版）。可以稍后重试，或手动执行：\n"
        f'  CMAKE_ARGS="-DGGML_CUDA=on" pip install --no-binary llama-cpp-python "{LLAMA_CPP_REQUIREMENT}"'
    )


def assert_llama_gpu_offload(llama_module: object | None = None) -> None:
    """Fail with a clear Chinese message if the installed llama-cpp-python is CPU-only."""
    if llama_module is None:
        import importlib

        llama_module = importlib.import_module("llama_cpp")
    check = getattr(llama_module, "llama_supports_gpu_offload", None)
    supported = bool(check()) if callable(check) else False
    if not supported:
        raise LlamaCppInstallError(
            "❌ 已安装的 llama-cpp-python 不支持 GPU offload（是 CPU 版本），LLM 会极慢。\n"
            "通常是 pip 选中了源码包、编译时没开 GGML_CUDA。请执行：\n"
            "  pip uninstall -y llama-cpp-python\n"
            "然后「代码执行程序 → 重启会话」并重新运行第 1、2 格（会按系统 CUDA 版本只装预编译 wheel）。"
        )


# ---------------------------------------------------------------- stale modules

# Packages whose on-disk version our installs may change while the kernel already has
# them imported (moshi downgrades Colab's torch 2.14+cu130 to 2.9+cu128 and numpy 2.4 -> 2.2).
RELOAD_SENSITIVE_PACKAGES: tuple[tuple[str, str], ...] = (
    ("torch", "torch"),
    ("numpy", "numpy"),
    ("huggingface_hub", "huggingface-hub"),
    ("gradio", "gradio"),
)

# cu12 runtime wheels faster-whisper/ctranslate2 4.x needs when moshi (which pulls them in
# via torch cu128) is not installed, e.g. T4 Coach-only on a CUDA 13 Colab image.
CUDA12_RUNTIME_PACKAGES: tuple[str, ...] = (
    "nvidia-cublas-cu12>=12.1,<13",
    "nvidia-cudnn-cu12>=9.1,<10",
)


def _normalize_version(version: str) -> str:
    return str(version or "").strip()


def _same_version(loaded: str, on_disk: str) -> bool:
    """PEP 440 comparison that tolerates a missing local label.

    ``torch.__version__`` is ``2.9.1+cu128`` while the dist-info of the same wheel may say
    ``2.9.1``: compare only the public part when one side has no ``+local`` label. When
    both have one (``+cu128`` vs ``+cu130``) the local label matters: it is a different wheel.
    """
    if loaded == on_disk:
        return True
    pub_a, _, local_a = loaded.partition("+")
    pub_b, _, local_b = on_disk.partition("+")
    if local_a and local_b:
        return False
    return pub_a == pub_b


def find_stale_imported_packages(
    *,
    modules: dict | None = None,
    installed_version: Callable[[str], str] | None = None,
    packages: Sequence[tuple[str, str]] = RELOAD_SENSITIVE_PACKAGES,
) -> list[tuple[str, str, str]]:
    """Return ``(module, loaded_version, installed_version)`` for modules imported in this
    kernel whose on-disk version has since changed (pip replaced them)."""
    import importlib
    import importlib.metadata

    mods = sys.modules if modules is None else modules
    if installed_version is None:
        importlib.invalidate_caches()

        def installed_version(dist: str) -> str:
            return importlib.metadata.version(dist)

    stale: list[tuple[str, str, str]] = []
    for module_name, dist_name in packages:
        module = mods.get(module_name)
        if module is None:
            continue
        loaded = _normalize_version(getattr(module, "__version__", ""))
        try:
            on_disk = _normalize_version(installed_version(dist_name))
        except Exception:
            continue
        if loaded and on_disk and not _same_version(loaded, on_disk):
            stale.append((module_name, loaded, on_disk))
    return stale


def restart_warning(stale: Sequence[tuple[str, str, str]]) -> str:
    """Big, unmissable notebook message asking to restart the runtime."""
    if not stale:
        return ""
    rows = "\n".join(f"    - {name}: 内存中 {loaded}  ≠  磁盘上 {disk}" for name, loaded, disk in stale)
    bar = "!" * 72
    return (
        f"{bar}\n"
        "⚠️⚠️⚠️  请重启运行时后从第 1 格重跑！（代码执行程序 → 重启会话）\n"
        "本格安装依赖时替换了已经加载进内存的包：\n"
        f"{rows}\n"
        "不重启直接继续，faster-whisper 等会加载到不匹配的 CUDA 库"
        "（例如 RuntimeError: Library libcublas.so.12 is not found）。\n"
        "重启后依赖已装好，第 2 格会很快跳过。\n"
        f"{bar}"
    )
