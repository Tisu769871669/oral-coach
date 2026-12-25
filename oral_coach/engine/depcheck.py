"""Post-install checks of the engine's Python environment (stdlib only; probes run in a subprocess).

Why a subprocess: the bootstrap process must not import torch & co. before ``os.execv`` (the
installs may have replaced them on disk), and a broken native extension can abort the
interpreter that imports it.

Two steps, both at the end of the ``deps`` stage:

1. :func:`repair_torch_companions` -- moshi (``torch<2.10``) downgrades Colab's preinstalled
   torch, but the preinstalled ``torchvision`` / ``torchaudio`` / ``torchcodec`` wheels are built
   for the original torch and no longer import (``operator torchvision::nms does not exist``).
   transformers imports torchvision whenever it is installed (``image_utils``), which broke
   ``Wav2Vec2ForCTC``. Nothing the engine runs needs these packages (checked: oral_coach,
   moshi 0.2.13, the PersonaPlex moshi fork, kokoro-onnx, faster-whisper, fastrtc, gradio,
   phonemizer, sphn; transformers treats them as optional), so a companion that **fails to
   import while torch imports fine** is uninstalled. One that imports fine is left alone.
   Reinstalling matching versions would need a torch -> torchvision version table and the
   right CUDA wheel index for whatever torch moshi picked; removing them cannot go stale.
2. :func:`self_check` -- import the modules Coach, Duplex and (when enabled) assessment need
   and return the ones that fail, so the stage report can name them.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from typing import Any, Callable, Iterable

TORCH_COMPANIONS = ("torchvision", "torchaudio", "torchcodec")

COACH_MODULES = ("llama_cpp", "faster_whisper", "kokoro_onnx", "onnxruntime", "gradio", "fastrtc", "soundfile")
DUPLEX_MODULES = {
    "moshi": ("torch", "moshi.models", "sphn", "sentencepiece"),
    "personaplex": ("torch", "moshi.models", "sphn"),
}
ASSESS_MODULES = ("torch", "transformers", "transformers:Wav2Vec2ForCTC", "phonemizer", "espeakng_loader")

PROBE_SCRIPT = r"""
import importlib, importlib.util, json, sys
out = {}
for spec in json.loads(sys.argv[1]):
    mod, _, attr = spec.partition(":")
    try:
        if importlib.util.find_spec(mod.split(".")[0]) is None:
            out[spec] = "missing"
            continue
        m = importlib.import_module(mod)
        if attr:
            getattr(m, attr)
        out[spec] = "ok"
    except BaseException as exc:  # noqa: BLE001 - report everything, never crash the probe
        cause = exc.__cause__ or exc.__context__
        msg = f"{type(exc).__name__}: {exc}"
        if cause is not None:
            msg += f" <- {type(cause).__name__}: {cause}"
        out[spec] = msg[:300]
print("@@PROBE@@" + json.dumps(out))
"""

Probe = Callable[[list[str]], dict[str, str]]
Log = Callable[[str], None]


def probe_imports(specs: Iterable[str], *, python: str = sys.executable, timeout: float = 300.0) -> dict[str, str]:
    """``{"module[:attr]": "ok" | "missing" | "<error>"}``, imported in a fresh interpreter."""
    specs = list(specs)
    try:
        proc = subprocess.run([python, "-c", PROBE_SCRIPT, json.dumps(specs)], capture_output=True, text=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {s: f"probe failed: {type(exc).__name__}" for s in specs}
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("@@PROBE@@"):
            try:
                return json.loads(line[len("@@PROBE@@"):])
            except ValueError:
                break
    tail = (proc.stderr or "").strip().splitlines()[-1:] or [f"exit {proc.returncode}"]
    return {s: f"probe crashed: {tail[0][:200]}" for s in specs}


def uninstall_cmd(packages: list[str], *, which: Callable[[str], str | None] | None = None) -> list[str]:
    if (which or shutil.which)("uv"):
        return ["uv", "pip", "uninstall", "--system", *packages]
    return [sys.executable, "-m", "pip", "uninstall", "-y", "-q", *packages]


def repair_torch_companions(
    run: Callable[[list[str]], int],
    *,
    probe: Probe = probe_imports,
    which: Callable[[str], str | None] | None = None,
    log: Log = print,
) -> list[str]:
    """Uninstall torchvision / torchaudio / torchcodec builds that no longer import. Returns them."""
    res = probe(["torch", *TORCH_COMPANIONS])
    if res.get("torch") != "ok":
        log(f"⚠️ torch 导入失败，跳过 torchvision/torchaudio 检查：{res.get('torch')}")
        return []
    broken = [p for p in TORCH_COMPANIONS if res.get(p) not in ("ok", "missing")]
    if not broken:
        return []
    for p in broken:
        log(f"⚠️ {p} 和当前的 torch 不配套（{res[p][:160]}），引擎用不到它，卸载")
    run(uninstall_cmd(broken, which=which))
    after = probe(broken)
    still = [p for p in broken if after.get(p) not in ("missing",)]
    if still:
        log(f"⚠️ 卸载后仍能找到：{', '.join(still)}")
    return [p for p in broken if p not in still]


def required_modules(config: Any, *, assess: bool) -> dict[str, tuple[str, ...]]:
    duplex = getattr(config, "duplex", None)
    groups: dict[str, tuple[str, ...]] = {"coach": COACH_MODULES}
    if getattr(duplex, "enabled", False):
        groups["duplex"] = DUPLEX_MODULES.get(getattr(duplex, "backend", "moshi"), DUPLEX_MODULES["moshi"])
    if assess:
        groups["assess"] = ASSESS_MODULES
    return groups


def self_check(config: Any, *, assess: bool, probe: Probe = probe_imports) -> dict[str, dict[str, str]]:
    """``{"coach": {spec: error}, "duplex": {...}, "assess": {...}}`` -- only failures; empty = all good."""
    groups = required_modules(config, assess=assess)
    specs = sorted({s for g in groups.values() for s in g})
    res = probe(specs)
    return {g: {s: res.get(s, "not probed") for s in mods if res.get(s) != "ok"} for g, mods in groups.items()}


def summarize(failures: dict[str, dict[str, str]]) -> str:
    """Short Chinese summary for the stage message (module names, not the full errors)."""
    names = {"coach": "对话", "duplex": "全双工", "assess": "发音评测"}
    parts = [f"{names.get(g, g)}：{', '.join(m.split(':')[-1] for m in bad)}" for g, bad in failures.items() if bad]
    return "；".join(parts)
