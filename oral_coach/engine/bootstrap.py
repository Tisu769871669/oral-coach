"""Notebook cells 1-4 as functions, shared by ``oral_coach.ipynb`` and the headless engine.

* :func:`step1_detect`  -- mount Drive (if available), resolve storage, detect GPU, select models.
* :func:`step2_install` -- install dependencies for the selected config (stdlib + pip).
* :func:`step3_cache`   -- download weights (Drive / local cache), optional Live2D assets,
  start the Coach LLM warm-up, create the assessment service.
* :func:`step4_launch`  -- start the web app (Gradio ``share=True`` + ``/avatar/``).

Steps 1-2 import only stdlib modules so the headless entry can install packages before
anything heavy (numpy / torch) is imported -- see :mod:`oral_coach.engine.__main__`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

Log = Callable[[str], None]

COACH_PACKAGES = (
    "gradio>=5.0,<6.0",
    "fastrtc[vad]>=0.0.28",
    "faster-whisper>=1.1.0",
    "kokoro-onnx>=0.4.9",
    "huggingface-hub>=0.25.0,<1.0.0",
    "soundfile>=0.12.1",
    "scipy>=1.11.0",
    "numpy>=1.26,<2.3",
)
# Pronunciation assessment: wav2vec2 via transformers 4.x (5.x needs huggingface-hub>=1.0,
# which conflicts with Gradio 5); phonemizer + espeak-ng loader are kokoro-onnx deps already.
ASSESS_PACKAGES = (
    "transformers>=4.45,<5",
    "phonemizer-fork>=3.3",
    "espeakng-loader>=0.2",
)
MOSHI_PACKAGES = (
    "moshi>=0.2.10",
    "bitsandbytes>=0.45,<0.50",
    "sphn>=0.2.0,<0.3.0",
    "sentencepiece>=0.2.0,<0.3",
)
PERSONAPLEX_PACKAGES = (
    "git+https://github.com/NVIDIA/personaplex.git#subdirectory=moshi",
    "accelerate>=0.34.0",
)
DRIVE_ROOT = "/content/drive/MyDrive/oral-coach"
HEADLESS_LOCAL_ROOT = "/content/oral-coach-data"


def _run(cmd: list[str], *, check: bool = True, log: Log = print) -> int:
    log(">> " + " ".join(cmd))
    return subprocess.run(cmd, check=check).returncode


def pip_install_cmd(packages: list[str], *, which: Callable[[str], str | None] | None = None) -> list[str]:
    """``uv pip install --system`` when uv is available (several times faster on Colab), else pip."""
    if (which or shutil.which)("uv"):
        return ["uv", "pip", "install", "--system", "-q", *packages]
    return [sys.executable, "-m", "pip", "install", "-q", *packages]


def ensure_uv(run: Callable[[list[str]], int] | None = None, *, which: Callable[[str], str | None] | None = None,
              log: Log = print) -> bool:
    if (which or shutil.which)("uv"):
        return True
    runner = run or (lambda cmd: _run(cmd, check=False, log=log))
    return runner([sys.executable, "-m", "pip", "install", "-q", "uv"]) == 0 and bool((which or shutil.which)("uv"))


# --------------------------------------------------------------------------- step 1


def step1_detect(
    *,
    llm_family: str = "qwen",
    duplex_backend: str = "moshi",
    moshi_voice: str = "female",
    duplex_precision: str = "auto",
    tts_voice: str = "af_heart",
    drive_cache_root: str = DRIVE_ROOT,
    data_root: str | None = None,
    models_dir: str | None = None,
    mount_drive: bool = True,
    log: Log = print,
) -> tuple[Any, Any, str | None]:
    """Cell 1: returns ``(paths, config, hf_token)``.

    Storage root: ``data_root`` (``ORAL_DATA_ROOT``) > Google Drive ``oral-coach/`` when
    mounted > ``/content/oral-coach-data`` (headless runs have no Drive FUSE mount).
    ``models_dir`` (``ORAL_MODELS_DIR``) can point the weight cache elsewhere, e.g. a
    dataset folder ExperimentRunner copied from Drive.
    """
    from oral_coach.gpu_config import check_hf_repo_access, detect_gpu, format_config_summary, select_config
    from oral_coach.paths import (
        StoragePaths,
        configure_cache_env,
        is_on_google_drive,
        mount_google_drive,
        read_hf_token,
        resolve_storage_paths,
    )

    if mount_drive:
        mount_google_drive()
    if data_root:
        root: str | None = data_root
    elif Path("/content/drive/MyDrive").exists():
        root = drive_cache_root
    elif Path("/content").is_dir():
        root = HEADLESS_LOCAL_ROOT
    else:
        root = None
    paths = resolve_storage_paths(root_override=root, create=True)
    if models_dir:
        m = Path(models_dir)
        paths = StoragePaths(
            root_dir=paths.root_dir,
            models_dir=m,
            hf_cache_dir=m / "hf_cache",
            whisper_dir=m / "whisper",
            kokoro_dir=m / "kokoro",
            sessions_dir=paths.sessions_dir,
            using_drive=paths.using_drive or is_on_google_drive(m),
        )
        paths.ensure_dirs()
    configure_cache_env(paths)
    hf_token = read_hf_token()
    log(f"HF_TOKEN 状态: {'已读取（已隐藏）' if hf_token else '未配置（使用免 token 模型）'}")
    gpu_info = detect_gpu()
    config = select_config(
        gpu_info,
        prefer_llm=llm_family,
        prefer_duplex=duplex_backend,
        moshi_voice=moshi_voice,
        duplex_precision=duplex_precision,
        tts_voice=tts_voice,
        hf_token=hf_token,
        access_checker=check_hf_repo_access if hf_token else None,
    )
    log(format_config_summary(config, cache_root=str(paths.root_dir)))
    return paths, config, hf_token


# --------------------------------------------------------------------------- step 2


def coach_packages(config: Any) -> list[str]:
    pkgs = list(COACH_PACKAGES)
    if not config.duplex.enabled and config.gpu.tier.value != "CPU":
        from oral_coach.install import CUDA12_RUNTIME_PACKAGES

        pkgs += list(CUDA12_RUNTIME_PACKAGES)
    return pkgs


def duplex_packages(config: Any) -> list[str]:
    if not config.duplex.enabled:
        return []
    return list(PERSONAPLEX_PACKAGES if config.duplex.backend == "personaplex" else MOSHI_PACKAGES)


def step2_install(
    config: Any,
    *,
    assess: bool = False,
    run: Callable[[list[str]], int] | None = None,
    log: Log = print,
    use_uv: bool = True,
    probe: Callable[[list[str]], dict[str, str]] | None = None,
) -> list[tuple[str, str, str]]:
    """Cell 2: install dependencies. Returns stale in-memory packages (restart needed).

    Ends with :func:`oral_coach.engine.depcheck.repair_torch_companions` (real installs, or
    when ``probe`` is given in tests): moshi downgrades torch and leaves Colab's torchvision /
    torchaudio / torchcodec builds broken; the broken ones are removed.
    """
    from oral_coach.install import (
        assert_llama_gpu_offload,
        find_stale_imported_packages,
        install_llama_cpp_python,
    )

    runner = run or (lambda cmd: _run(cmd, check=True, log=log))
    if shutil.which("apt-get") and (not shutil.which("ffmpeg") or config.duplex.enabled):
        safe = run or (lambda cmd: _run(cmd, check=False, log=log))
        safe(["apt-get", "update", "-qq"])
        safe(["apt-get", "install", "-y", "-qq", "ffmpeg", "libopus-dev"])

    gpu_expected = config.gpu.tier.value != "CPU"
    llama_ready = False
    llama_was_imported = "llama_cpp" in sys.modules
    try:
        import llama_cpp  # type: ignore[import-not-found]

        llama_ready = (not gpu_expected) or bool(llama_cpp.llama_supports_gpu_offload())
    except ImportError:
        pass
    if llama_ready:
        log("✅ llama-cpp-python 已安装（GPU offload 可用），跳过")
    else:
        if llama_was_imported:
            log("⚠️ 检测到 CPU 版 llama-cpp-python，先卸载再装 CUDA 预编译 wheel")
            (run or (lambda cmd: _run(cmd, check=False, log=log)))(
                [sys.executable, "-m", "pip", "uninstall", "-y", "-q", "llama-cpp-python"]
            )
        tag = install_llama_cpp_python(gpu_expected=gpu_expected, run=run)
        log(f"✅ llama-cpp-python 预编译 wheel 安装完成（{tag}）")
        if gpu_expected and run is None:
            if llama_was_imported:
                raise RuntimeError(
                    "已重装 GPU 版 llama-cpp-python，但旧的 CPU 版已加载在当前会话里："
                    "请「代码执行程序 → 重启会话」后从第 1 格重新运行。"
                )
            import llama_cpp  # type: ignore[import-not-found]

            assert_llama_gpu_offload(llama_cpp)

    if use_uv and run is None:
        ensure_uv(log=log)
    pkgs = coach_packages(config) + (list(ASSESS_PACKAGES) if assess else [])
    runner(pip_install_cmd(pkgs) if use_uv else [sys.executable, "-m", "pip", "install", "-q", *pkgs])
    dpk = duplex_packages(config)
    if dpk:
        runner(pip_install_cmd(dpk) if use_uv else [sys.executable, "-m", "pip", "install", "-q", *dpk])
    else:
        log("ℹ️ Duplex 模式当前已禁用，跳过全双工依赖安装。")
    if run is None or probe is not None:
        from oral_coach.engine.depcheck import probe_imports, repair_torch_companions

        safe = run or (lambda cmd: _run(cmd, check=False, log=log))
        removed = repair_torch_companions(safe, probe=probe or probe_imports, log=log)
        if removed:
            log(f"✅ 已卸载和 torch 不配套的：{', '.join(removed)}")
    log("✅ 所有依赖安装完成！")
    # Caller prints install.restart_warning(stale) (notebook); the headless entry execs a
    # fresh interpreter instead, so stale modules cannot happen there.
    return find_stale_imported_packages()


# --------------------------------------------------------------------------- step 3


# rclone config / remote for the heads: oral_coach.assess.gate.rclone_conf_path() / head_remote()
# (ORAL_ASSESS_HEAD_REMOTE > the only remote in the runner's config > gdrive).


def head_root(paths: Any) -> Path:
    """Where GOPT-lite heads live: ``ORAL_ASSESS_HEAD_DIR``, else ``<models>/assess`` (Drive in
    notebook mode), else the head shipped with the repository (``eval/heads``)."""
    if os.environ.get("ORAL_ASSESS_HEAD_DIR"):
        return Path(os.environ["ORAL_ASSESS_HEAD_DIR"])
    stored = Path(paths.models_dir) / "assess"
    shipped = Path(__file__).resolve().parents[2] / "eval" / "heads"
    return shipped if shipped.is_dir() and not any(stored.glob("*/head.npz")) else stored


def fetch_heads_from_drive(local_root: Path, *, run: Callable[[list[str]], int] | None = None, log: Log = print) -> bool:
    """Headless runs have no Drive mount: copy the small head files of ``oral-coach/models/assess``
    (``recommended.json``, ``<version>/head.json|metrics.json|head.npz``) with the runner's
    short-lived rclone config (``/dev/shm/.autolab_rclone.conf``; remote name read from it)."""
    from oral_coach.assess.gate import fetch_small_files

    return fetch_small_files(local_root, run=run, log=log)


def recommended_model(root: Path) -> str | None:
    """Phoneme model picked by tools/colab_assess_job.py (``<root>/recommended.json``)."""
    from oral_coach.assess.gate import recommended_model as _rec

    return _rec(root)


def resolve_assess(raw_mode: str | None, paths: Any, config: Any, *, log: Log = print) -> Any:
    """``ORAL_ASSESS=auto|1|0`` -> :class:`oral_coach.assess.gate.AssessDecision` (stdlib only).

    Decided once in the bootstrap stage (before the pip installs) and handed to the serve
    stage through ``$ORAL_ASSESS_DECISION`` (``os.execv`` keeps the environment).
    """
    from oral_coach.assess.gate import DECISION_ENV, AssessDecision, decide

    cached = AssessDecision.from_json(os.environ.get(DECISION_ENV))
    if cached is not None:
        return cached
    gpu = getattr(config, "gpu", None)
    tier = getattr(getattr(gpu, "tier", None), "value", "")
    vram = 0.0 if tier == "CPU" else float(getattr(gpu, "vram_gb", 0.0) or 0.0)
    decision = decide(
        raw_mode,
        head_root=head_root(paths),
        vram_gb=vram,
        duplex=bool(getattr(getattr(config, "duplex", None), "enabled", False)),
        model_override=os.environ.get("ORAL_ASSESS_MODEL") or None,
        fetch=lambda root: fetch_heads_from_drive(root, log=log),
    )
    os.environ[DECISION_ENV] = decision.to_json()
    log(f"  [assess] {decision.summary_zh()}" + (f" ({decision.detail})" if decision.detail else ""))
    return decision


def build_assessor(
    paths: Any,
    controller_sink: Callable[..., None] | None = None,
    *,
    model_id: str | None = None,
    head_version: str | None = None,
    log: Log = print,
) -> Any:
    """Assessment service: wav2vec2 phoneme model (lazy) + a validated GOPT-lite head, if any.

    ``head_version`` (from the ``auto`` decision) pins the head that passed the gate;
    otherwise the newest head passing the pronunciation gate is used (``ORAL_ASSESS=1``).
    """
    from oral_coach.assess.head import check_head_dir, find_validated_head
    from oral_coach.assess.pronunciation import DEFAULT_PHONEME_MODEL, PhonemeCTCModel, PronunciationScorer
    from oral_coach.assess.service import AssessmentService

    root = head_root(paths)
    if not root.is_dir():
        fetch_heads_from_drive(root, log=log)
    model_id = model_id or os.environ.get("ORAL_ASSESS_MODEL") or recommended_model(root) or DEFAULT_PHONEME_MODEL
    model = PhonemeCTCModel(model_id, device="auto", cache_dir=paths.hf_cache_dir / "hub")
    if head_version:
        head, info = check_head_dir(root / head_version, phoneme_model=model_id)
        infos = [info]
    else:
        head, infos = find_validated_head(root, phoneme_model=model_id)
    if head is not None:
        log(f"  [assess] using validated GOPT-lite head {head.version}")
    else:
        reasons = "; ".join(f"{Path(i['dir']).name}: {i['reason']}" for i in infos[:3]) or "none found"
        log(f"  [assess] no validated head ({reasons}) -> GOP scores, validated=false")

    def factory() -> Any:
        return PronunciationScorer(model, asr_name="faster-whisper", head=head)

    return AssessmentService(
        factory,
        on_result=controller_sink,
        on_error=lambda msg: log(f"⚠️ 发音评测失败（不影响对话）：{msg}"),
    )


def step3_cache(
    paths: Any,
    config: Any,
    hf_token: str | None,
    *,
    preload_duplex: bool = True,
    download_live2d: bool = False,
    live2d_phone_textures: bool = True,
    check_sprite2d: bool = True,
    assess: bool = False,
    assess_decision: Any = None,
    progress: Callable[[str, float, str], None] | None = None,
    log: Log = print,
) -> Any:
    """Cell 3: coordinator + weights. Returns the coordinator (``.assessor`` attached if enabled).

    ``assess_decision`` (engine, :func:`resolve_assess`) overrides ``assess`` and pins the
    phoneme model and head version that passed the ``auto`` gate.
    """
    pinned_model = pinned_head = None
    if assess_decision is not None:
        assess = bool(assess_decision.enabled)
        pinned_model, pinned_head = assess_decision.phoneme_model, assess_decision.head_version
    from oral_coach.coordinator import ModelCoordinator

    def report(step: str, frac: float, message: str) -> None:
        log(f"  [{step}] {message}")
        if progress is not None:
            try:
                progress(step, frac, message)
            except Exception:
                pass

    coordinator = ModelCoordinator(config=config, paths=paths, hf_token=hf_token)
    report("weights", 0.05, f"检查/下载模型权重至 {paths.models_dir}")
    cached = coordinator.preload_weights(include_duplex=preload_duplex)
    for key, val in cached.items():
        log(f"  - {key:6s}: {val}")
    report("weights", 0.7, "对话模型权重就绪")

    if assess:
        try:
            from oral_coach.assess.pronunciation import DEFAULT_PHONEME_MODEL, PhonemeCTCModel

            model_id = (pinned_model or os.environ.get("ORAL_ASSESS_MODEL") or recommended_model(head_root(paths))
                        or DEFAULT_PHONEME_MODEL)
            PhonemeCTCModel(model_id, cache_dir=paths.hf_cache_dir / "hub").ensure_downloaded()
            report("weights", 0.8, f"发音评测模型就绪：{model_id}")
        except Exception as exc:  # noqa: BLE001 - assessment is optional
            log(f"⚠️ 发音评测模型下载失败（不影响对话）：{exc}")
            assess = False
            if assess_decision is not None:
                from dataclasses import replace

                assess_decision = replace(assess_decision, enabled=False, reason="download_failed")

    if download_live2d:
        try:
            from oral_coach.live2d_assets import prepare_live2d_assets

            report_ = prepare_live2d_assets(paths.root_dir, mobile_textures=live2d_phone_textures)
            for line in report_.summary_lines_zh():
                log("   " + line)
        except Exception as exc:  # noqa: BLE001
            log(f"⚠️ Live2D 资源准备失败（不影响语音对练）：{exc}")
    if check_sprite2d:
        try:
            from oral_coach.sprite2d import resolve_sprite2d_pack

            for cid in ("maple", "sage", "iris"):
                res = resolve_sprite2d_pack(cid, f"avatars2d/{cid}", storage_root=paths.root_dir)
                log(f"  {'✅' if res.available else '⚠️'} 2D 立绘 {cid}: {res.pack_dir if res.available else res.reason}")
        except Exception as exc:  # noqa: BLE001
            log(f"⚠️ 2D 立绘素材检查失败：{exc}")

    report("weights", 0.9, "加载语音识别模型")
    coordinator.stt.load()
    coordinator.start_coach_warmup()
    if assess:
        # Scored per finished turn by the engine's SessionManager (oral_coach.session_v4);
        # the Coach pipeline itself only needs word timestamps.
        coordinator.assessor = build_assessor(  # type: ignore[attr-defined]
            paths, model_id=pinned_model, head_version=pinned_head if assess_decision is not None
            and assess_decision.reason == "validated_head" else None, log=log)
        if assess_decision is None:
            coordinator.assessor.warmup()  # notebook: load in the background
        else:
            # Engine: load now so "loaded" is the real result (a torch/torchvision
            # mismatch made Wav2Vec2ForCTC unimportable while the status said loaded).
            report("weights", 0.95, "加载并预热发音评测模型")
            error = coordinator.assessor.load_now()
            if error:
                from dataclasses import replace

                log(f"⚠️ 发音评测模型加载失败，本次关闭评测（不影响对话）：{error}")
                coordinator.assessor.stop(timeout=1.0)
                coordinator.assessor = None  # type: ignore[attr-defined]
                assess_decision = replace(assess_decision, enabled=False, reason="load_failed", detail=error[:200])
            else:
                coordinator.assessor.start()
    else:
        coordinator.assessor = None  # type: ignore[attr-defined]
    coordinator.assess_decision = assess_decision  # type: ignore[attr-defined]
    report("weights", 1.0, "权重缓存检查完成，Coach 大模型在后台预热")
    return coordinator


# --------------------------------------------------------------------------- step 4


def step4_launch(
    coordinator: Any,
    *,
    frontend: str = "avatar",
    character: str = "maple",
    share: bool = True,
    hf_token: str | None = None,
    guard: dict[str, Any] | None = None,
    on_app_ready: Callable[[Any, Any], None] | None = None,
    block: bool | None = None,
    server_port: int | None = None,
    quiet_links: bool = False,
) -> Any:
    """Cell 4: start the web app. ``guard`` / ``on_app_ready`` are used by the engine."""
    if frontend == "gradio":
        from oral_coach.ui import launch_ui

        return launch_ui(coordinator, share=share, hf_token=hf_token, debug=False, server_port=server_port)
    from oral_coach.avatar_app import launch_app

    def _ready(app: Any, controller: Any) -> None:
        assessor = getattr(coordinator, "assessor", None)
        if assessor is not None:
            assessor.on_result = controller.on_assessment
        if on_app_ready is not None:
            on_app_ready(app, controller)

    return launch_app(
        coordinator,
        frontend="avatar",
        share=share,
        hf_token=hf_token,
        character_id=character,
        guard=guard,
        on_app_ready=_ready,
        block=block,
        server_port=server_port,
        quiet_links=quiet_links,
    )
