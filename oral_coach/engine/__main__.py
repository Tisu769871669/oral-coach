"""Headless engine entry: ``python -m oral_coach.engine`` (what oral-hub runs via ExperimentRunner).

Stage ``bootstrap`` (stdlib only): load the env file, validate config, report stages
``gpu`` / ``deps`` to the hub, detect the GPU and pip-install the dependencies -- then
``exec`` a fresh interpreter for stage ``serve``. The fresh process matters: installing
moshi swaps torch/numpy on disk, and a process that already imported them would keep the
stale copies (the "restart the runtime" problem of the notebook).

Stage ``serve``: download / cache weights (``weights``), launch Gradio ``share=True`` with
the access guard, ``register`` the ``https://<id>.gradio.live`` URL, report LLM warm-up
progress (``warmup`` -> ``ready``), heartbeat every 20 s, and block until a shutdown reason
fires (idle 15 min, 2 h hard limit, ``POST /avatar/api/engine/shutdown``, hub stop, SIGTERM).
Then finalize (review + ingest / outbox) and exit with code 0, which ExperimentRunner
treats as "job finished" and releases the VM.

Exit codes: 0 finished normally; 2 configuration error; 1 startup failure.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from typing import Any

from oral_coach.engine.config import EngineConfig, EngineConfigError, default_env_file, load_env_file

STAGE_ENV = "ORAL_ENGINE_STAGE"


def _log(msg: str) -> None:
    print(msg, flush=True)


def _hub_for(cfg: EngineConfig) -> Any:
    from oral_coach.engine.hub_client import HubClient

    return HubClient(cfg.hub_url, cfg.engine_id, cfg.hub_auth(), log=_log)


def _load_config(args: argparse.Namespace) -> EngineConfig:
    env_file = args.env_file or default_env_file(os.environ)
    loaded = load_env_file(env_file, os.environ, delete=not args.keep_env_file)
    if loaded:
        _log(f"[engine] loaded {len(loaded)} settings from env file (file removed)")
    if args.dev:
        os.environ.setdefault("ORAL_ENGINE_DEV", "1")
        os.environ.setdefault("ORAL_SHARE", "0")
    if args.no_install:
        os.environ["ORAL_INSTALL_DEPS"] = "0"
    return EngineConfig.from_env()


def _deps_self_check(config: Any, assess: Any) -> tuple[Any, dict[str, dict[str, str]]]:
    """Import what Coach / Duplex / assessment need in a subprocess (oral_coach.engine.depcheck).

    Assessment modules that do not import turn assessment off (``reason=load_failed``) and the
    decision handed to the serve stage is updated, so nothing tries to load the model later.
    """
    from dataclasses import replace

    from oral_coach.assess.gate import DECISION_ENV
    from oral_coach.engine.depcheck import self_check, summarize

    failures = self_check(config, assess=bool(assess.enabled))
    for group, bad in failures.items():
        for spec, err in bad.items():
            _log(f"[engine] self-check {group}: {spec}: {err}")
    if failures.get("assess"):
        detail = "import " + ", ".join(f"{k}: {v}" for k, v in failures["assess"].items())
        assess = replace(assess, enabled=False, reason="load_failed", detail=detail[:200])
        os.environ[DECISION_ENV] = assess.to_json()
        _log(f"  [assess] {assess.summary_zh()} ({summarize({'assess': failures['assess']})})")
    return assess, failures


def stage_bootstrap(args: argparse.Namespace, cfg: EngineConfig) -> int:
    from oral_coach.engine.bootstrap import resolve_assess, step1_detect, step2_install
    from oral_coach.engine.depcheck import summarize
    from oral_coach.engine.lifecycle import Watchdog

    hub = _hub_for(cfg)

    def _fire(reason: str) -> None:
        _log(f"[engine] watchdog fired: {reason}")
        hub.stage("error", message=reason, detail={"code": "stage_timeout" if reason.startswith("stage") else "watchdog"})
        os._exit(1)

    watchdog = Watchdog(cfg.deadline, on_fire=_fire).start()  # before any pip install
    hub.stage("gpu", progress=1.0, message="Colab VM 已就绪，引擎启动中")
    try:
        paths, config, _token = step1_detect(
            llm_family=cfg.llm_family,
            duplex_backend=cfg.duplex_backend,
            moshi_voice=cfg.moshi_voice,
            duplex_precision=cfg.duplex_precision,
            data_root=cfg.data_root,
            models_dir=os.environ.get("ORAL_MODELS_DIR"),
            mount_drive=False,  # headless: drive.mount() needs an interactive notebook
            log=_log,
        )
        assess = resolve_assess(cfg.assess_mode, paths, config, log=_log)  # before installing its deps
        if cfg.install_deps:
            watchdog.stage("deps", cfg.stage_timeout_s)
            hub.stage("deps", progress=0.0, message=f"安装依赖（{assess.summary_zh()}）",
                      detail={"assess": assess.public()})
            step2_install(config, assess=assess.enabled, log=_log)
            assess, failures = _deps_self_check(config, assess)
            bad = summarize(failures)
            if failures.get("coach"):
                _log(f"[engine] dependency self-check failed: {json.dumps(failures, ensure_ascii=False)[:2000]}")
                hub.stage("error", message=f"依赖自检失败（{bad}）",
                          detail={"code": "deps_selfcheck", "selfcheck": failures})
                return 1
            hub.stage("deps", progress=1.0,
                      message=("依赖安装完成，自检通过" if not bad else f"依赖安装完成，自检失败（{bad}）")
                      + f"；{assess.summary_zh()}",
                      detail={"selfcheck": failures, "assess": assess.public()})
            watchdog.stage(None)
    except Exception as exc:  # noqa: BLE001
        _log(f"[engine] bootstrap failed: {type(exc).__name__}: {exc}")
        hub.stage("error", message=f"安装依赖失败：{type(exc).__name__}")
        return 1
    if args.stage == "bootstrap":
        return 0
    os.environ[STAGE_ENV] = "serve"
    argv = [sys.executable, "-m", "oral_coach.engine", "--stage", "serve"]
    if args.dev:
        argv.append("--dev")
    sys.stdout.flush()
    os.execv(sys.executable, argv)
    return 0  # pragma: no cover


def stage_serve(args: argparse.Namespace, cfg: EngineConfig) -> int:
    from oral_coach.engine.bootstrap import resolve_assess, step1_detect, step3_cache, step4_launch
    from oral_coach.engine.lifecycle import Lifecycle
    from oral_coach.engine.serve import EngineRuntime, default_outbox_dir, watch_warmup

    runtime = EngineRuntime(cfg, hub=_hub_for(cfg), lifecycle=Lifecycle(cfg), log=_log)
    runtime.install_signal_handlers()
    watchdog = runtime.start_watchdog()  # global deadline + stage timeouts
    _log("[engine] config: " + ", ".join(f"{k}={v}" for k, v in cfg.public_summary().items()))
    try:
        paths, config, hf_token = step1_detect(
            llm_family=cfg.llm_family,
            duplex_backend=cfg.duplex_backend,
            moshi_voice=cfg.moshi_voice,
            duplex_precision=cfg.duplex_precision,
            data_root=cfg.data_root,
            models_dir=os.environ.get("ORAL_MODELS_DIR"),
            mount_drive=False,  # headless: drive.mount() needs an interactive notebook
            log=_log,
        )
        runtime.outbox_dir = default_outbox_dir(cfg, paths.root_dir)
        assess = resolve_assess(cfg.assess_mode, paths, config, log=_log)  # cached by the bootstrap stage
        runtime.assess_decision = assess
        watchdog.stage("weights", cfg.stage_timeout_s)
        runtime.stage("weights", progress=0.0, message=f"下载/检查模型权重（{assess.summary_zh()}）",
                      detail={"assess": assess.public()})
        coordinator = step3_cache(
            paths,
            config,
            hf_token,
            preload_duplex=False,  # Duplex weights download in the background after "ready"
            download_live2d=os.environ.get("ORAL_LIVE2D", "0") == "1",
            check_sprite2d=False,
            assess_decision=assess,
            progress=lambda _s, frac, msg: runtime.stage("weights", progress=frac, message=msg),
            log=_log,
        )
        watchdog.stage(None)
        runtime.coordinator = coordinator
        runtime.assess_decision = getattr(coordinator, "assess_decision", None) or assess
        launched = step4_launch(
            coordinator,
            character=cfg.character,
            share=cfg.share,
            hf_token=hf_token,
            guard=runtime.guard(),
            on_app_ready=runtime.on_app_ready,
            block=False,
            server_port=cfg.server_port,
            quiet_links=True,
        )
        runtime.launched = launched
        runtime.register(getattr(launched, "share_url", None), getattr(launched, "local_url", ""))
    except Exception as exc:  # noqa: BLE001
        _log(f"[engine] startup failed: {type(exc).__name__}: {exc}")
        runtime.hub.stage("error", message=f"启动失败：{type(exc).__name__}")
        return 1

    watch_warmup(runtime, coordinator)
    if config.duplex.enabled:
        threading.Thread(target=_download_duplex, args=(coordinator,), name="oral-duplex-dl", daemon=True).start()
    return runtime.serve_forever()


def _download_duplex(coordinator: Any) -> None:
    try:
        if hasattr(coordinator.duplex, "ensure_downloaded"):
            coordinator.duplex.ensure_downloaded()
            _log("[engine] duplex weights cached")
    except Exception as exc:  # noqa: BLE001
        _log(f"[engine] duplex weight download failed: {type(exc).__name__}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m oral_coach.engine", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=["all", "bootstrap", "serve"], default=os.environ.get(STAGE_ENV, "all"))
    ap.add_argument("--env-file", default=None, help="KEY=VALUE file with ORAL_* settings (deleted after reading)")
    ap.add_argument("--keep-env-file", action="store_true", help="do not delete the env file (debug)")
    ap.add_argument("--no-install", action="store_true", help="skip pip installs (deps already present)")
    ap.add_argument("--dev", action="store_true", help="local dev: no hub, ORAL_SHARE=0, auth optional")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = _load_config(args)
    except EngineConfigError as exc:
        _log(f"[engine] configuration error: {exc}")
        return 2
    if args.stage == "serve":
        return stage_serve(args, cfg)
    return stage_bootstrap(args, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
