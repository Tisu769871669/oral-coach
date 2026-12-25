"""Regression tests for the six issues found in the v2 Colab L4 run (ac55491)."""

from __future__ import annotations

import errno
import json
import os
import stat
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import nbformat
import numpy as np
import pytest

from oral_coach import install
from oral_coach.coach import CoachPipeline
from oral_coach.duplex import (
    FRAME_BUDGET_MS,
    FrameTimingStats,
    MoshiDuplexEngine,
    fix_qlinear_scales,
    is_q8_checkpoint,
)
from oral_coach.gpu_config import GPUInfo, GPUTier, select_config
from oral_coach.hf_download import prime_symlink_support, safe_hf_hub_download, safe_snapshot_download
from oral_coach.paths import configure_cache_env, is_on_google_drive, resolve_storage_paths
from oral_coach.review import (
    ReviewGenerator,
    estimate_review_max_tokens,
    extract_json_object,
    looks_like_json_fragment,
    repair_truncated_json,
)
from oral_coach.session import ErrorItem, PracticeSession
from oral_coach.share_link import (
    ShareLinkError,
    folder_supports_executables,
    prepare_share_binary,
    require_share_url,
)
from tests.test_coach_pipeline import FakeLLM, FakeSTT, FakeTTS

REPO_ROOT = Path(__file__).resolve().parent.parent
L4 = GPUInfo(name="NVIDIA L4", vram_gb=22.5, tier=GPUTier.L4)


# ============================================================ 1. llama-cpp wheel


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("| NVIDIA-SMI 580.82   Driver Version: 580.82   CUDA Version: 13.0 |", (13, 0)),
        ("Cuda compilation tools, release 12.4, V12.4.131", (12, 4)),
        ('{"cuda": {"name": "CUDA SDK", "version": "12.6.3"}}', (12, 6)),
        ("no gpu here", None),
    ],
)
def test_parse_cuda_version(text: str, expected: tuple[int, int] | None) -> None:
    assert install.parse_cuda_version(text) == expected


def test_wheel_tag_mapping() -> None:
    assert install.llama_cpp_wheel_tags((13, 0)) == ["cu130"]
    assert install.llama_cpp_wheel_tags((13, 2)) == ["cu130"]
    assert install.llama_cpp_wheel_tags((12, 4)) == ["cu124", "cu123", "cu122", "cu121"]
    assert install.llama_cpp_wheel_tags((12, 8))[0] == "cu125"  # newest 12.x wheel published
    assert install.llama_cpp_wheel_tags((11, 8)) == []
    assert install.llama_cpp_wheel_tags(None) == []


def test_pip_command_forbids_source_builds() -> None:
    cmd = install.llama_cpp_pip_command("cu130", python="py")
    assert "--only-binary=llama-cpp-python" in cmd
    assert f"{install.LLAMA_CPP_WHEEL_BASE}/cu130" in cmd
    assert cmd[:4] == ["py", "-m", "pip", "install"]


def test_quiet_pip_reports_resources_and_exit_without_logging_command(capsys) -> None:
    cmd = [sys.executable, "-c", "import time; time.sleep(0.1); raise SystemExit(7)", "private-argument"]
    assert install._run_llama_pip(cmd, interval=0.02) == 7
    output = capsys.readouterr().out
    assert "[llama-pip] start python=" in output and "free_mib=" in output
    assert "[llama-pip] elapsed_s=" in output and "[llama-pip] rc=7" in output
    assert "private-argument" not in output


def test_pip_metrics_are_optional_and_numeric(monkeypatch) -> None:
    def fake_read(path):
        if path.name == "memory.events":
            return "oom 3\noom_kill 2\n"
        if path.name == "status":
            return "VmRSS: 1024 kB\n"
        if path.name == "memory.max":
            return "max"
        raise OSError()

    monkeypatch.setattr(Path, "read_text", fake_read)
    metrics = install._pip_resources(42)
    assert "oom_kill=2" in metrics and "pip_rss_kib=1024" in metrics
    assert "limit_bytes" not in metrics and "available_kib" not in metrics


def test_detect_prefers_nvidia_smi() -> None:
    outputs = {"nvidia-smi": "CUDA Version: 13.0"}
    version = install.detect_system_cuda_version(run=lambda cmd: outputs.get(cmd[0], ""), cuda_root="/nope")
    assert version == (13, 0)


def test_install_tries_tags_in_order_and_never_builds() -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> int:
        calls.append(cmd)
        return 0 if cmd[-2].endswith("cu123") else 1

    tag = install.install_llama_cpp_python(gpu_expected=True, run=fake_run, cuda_version=(12, 4), python="py")
    assert tag == "cu123"
    assert [c[-2].rsplit("/", 1)[-1] for c in calls] == ["cu124", "cu123"]
    assert all("--only-binary=llama-cpp-python" in c for c in calls)

    with pytest.raises(install.LlamaCppInstallError, match="禁止回退到源码编译"):
        install.install_llama_cpp_python(gpu_expected=True, run=lambda c: 1, cuda_version=(13, 0))
    with pytest.raises(install.LlamaCppInstallError, match="CUDA"):
        install.install_llama_cpp_python(gpu_expected=True, run=lambda c: 0, cuda_version=(11, 8))
    assert install.install_llama_cpp_python(gpu_expected=False, run=lambda c: 0) == "cpu"


def test_assert_gpu_offload() -> None:
    install.assert_llama_gpu_offload(SimpleNamespace(llama_supports_gpu_offload=lambda: True))
    with pytest.raises(install.LlamaCppInstallError, match="CPU 版本"):
        install.assert_llama_gpu_offload(SimpleNamespace(llama_supports_gpu_offload=lambda: False))


def test_notebook_cell2_uses_cuda_matched_binary_install() -> None:
    nb = nbformat.read(str(REPO_ROOT / "oral_coach.ipynb"), as_version=4)
    code = [c.source for c in nb.cells if c.cell_type == "code"]
    from tests.notebook_paths import notebook_code_path

    cell2 = notebook_code_path(1)
    assert "install_llama_cpp_python" in cell2
    assert "llama_supports_gpu_offload" in cell2
    assert "abetlen.github.io/llama-cpp-python/whl/cu124" not in cell2
    assert "duplex_precision=DUPLEX_PRECISION" in code[0]


# ============================================================ 2. Drive-safe HF downloads


class FakeHub:
    """Mimics huggingface_hub: symlink probe is not thread-safe, first download hits EIO."""

    def __init__(self, fail_times: int = 1) -> None:
        self.fail_times = fail_times
        self.calls: list[dict] = []
        self.probes: list[tuple[str, str]] = []
        self.file_download = SimpleNamespace(are_symlinks_supported=self._probe)

    def _probe(self, cache_dir: str) -> bool:
        self.probes.append((cache_dir, threading.current_thread().name))
        return True

    def _maybe_fail(self, kwargs: dict) -> None:
        self.calls.append(kwargs)
        if len(self.calls) <= self.fail_times:
            raise OSError(errno.EIO, "Input/output error")

    def snapshot_download(self, **kwargs):
        self._maybe_fail(kwargs)
        return str(Path(kwargs["cache_dir"]) / "snapshot")

    def hf_hub_download(self, **kwargs):
        self._maybe_fail(kwargs)
        return str(Path(kwargs["cache_dir"]) / kwargs["filename"])


def test_snapshot_download_single_worker_probe_and_retry(tmp_path: Path) -> None:
    hub = FakeHub(fail_times=1)
    sleeps: list[float] = []
    out = safe_snapshot_download("kyutai/moshika-pytorch-bf16", cache_dir=tmp_path, hub=hub, sleep=sleeps.append)
    assert out.endswith("snapshot")
    assert len(hub.calls) == 2  # EIO once, then success
    assert all(call["max_workers"] == 1 for call in hub.calls)
    assert hub.probes == [(str(tmp_path), threading.current_thread().name)]
    assert sleeps == [1.0]


def test_hf_hub_download_retries_then_gives_up(tmp_path: Path) -> None:
    hub = FakeHub(fail_times=1)
    assert safe_hf_hub_download("r", "f.gguf", cache_dir=tmp_path, hub=hub, sleep=lambda s: None).endswith("f.gguf")
    stubborn = FakeHub(fail_times=99)
    with pytest.raises(OSError):
        safe_hf_hub_download("r", "f.gguf", cache_dir=tmp_path, hub=stubborn, retries=2, sleep=lambda s: None)
    assert len(stubborn.calls) == 2


def test_non_transient_errors_are_not_retried(tmp_path: Path) -> None:
    class PermHub(FakeHub):
        def snapshot_download(self, **kwargs):
            self.calls.append(kwargs)
            raise OSError(errno.EACCES, "denied")

    hub = PermHub()
    with pytest.raises(OSError):
        safe_snapshot_download("r", cache_dir=tmp_path, hub=hub, sleep=lambda s: None)
    assert len(hub.calls) == 1


def test_prime_symlink_support_without_probe(tmp_path: Path) -> None:
    assert prime_symlink_support(None, hub=FakeHub()) is None
    assert prime_symlink_support(tmp_path / "x", hub=SimpleNamespace()) is None


def test_whisper_predownload_uses_safe_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from oral_coach import hf_download
    from oral_coach.stt import WHISPER_ALLOW_PATTERNS, FasterWhisperSTT

    seen: dict = {}

    def fake_safe(repo_id, **kwargs):
        seen.update(kwargs, repo_id=repo_id)
        (tmp_path / "snap").mkdir(exist_ok=True)
        return str(tmp_path / "snap")

    monkeypatch.setattr(hf_download, "safe_snapshot_download", fake_safe)
    cfg = select_config(L4)
    paths = resolve_storage_paths(root_override=tmp_path / "root", create=True)
    stt = FasterWhisperSTT(cfg.stt, paths)
    assert stt.ensure_downloaded() == str(tmp_path / "snap")
    assert seen["repo_id"] == cfg.stt.model_id
    assert seen["allow_patterns"] == list(WHISPER_ALLOW_PATTERNS)
    assert seen["cache_dir"] == paths.whisper_dir


# ============================================================ 3. share link / HF_HOME


def test_cache_env_keeps_hf_home_local_when_storage_on_drive(tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    (drive / "MyDrive").mkdir(parents=True)
    paths = resolve_storage_paths(drive_mount=drive)
    assert paths.using_drive
    env: dict[str, str] = {}
    configure_cache_env(paths, env=env, local_home=tmp_path / "local" / "hf_home")
    assert env["HF_HOME"] == str(tmp_path / "local" / "hf_home")
    assert not env["HF_HOME"].startswith(str(drive))
    assert not env["XDG_CACHE_HOME"].startswith(str(drive))
    # Weights still persist on Drive.
    assert env["HF_HUB_CACHE"] == str(paths.hf_cache_dir / "hub")
    assert env["HUGGINGFACE_HUB_CACHE"].startswith(str(drive))
    assert env["TORCH_HOME"].startswith(str(drive))


def test_is_on_google_drive() -> None:
    assert is_on_google_drive("/content/drive/MyDrive/oral-coach/models")
    assert not is_on_google_drive("/content/hf_home")


def _fake_tunneling(folder: Path) -> SimpleNamespace:
    return SimpleNamespace(BINARY_FOLDER=folder, BINARY_PATH=str(folder / "frpc_linux_amd64_v0.3"))


def test_prepare_share_binary_relocates_from_drive(tmp_path: Path) -> None:
    tunneling = _fake_tunneling(Path("/content/drive/MyDrive/oral-coach/models/hf_cache/gradio/frpc"))
    blocks = SimpleNamespace(BINARY_FOLDER=tunneling.BINARY_FOLDER, BINARY_PATH=tunneling.BINARY_PATH)
    used = prepare_share_binary(tunneling=tunneling, blocks_module=blocks, local_dir=tmp_path / "frpc")
    assert used == tmp_path / "frpc"
    assert tunneling.BINARY_PATH == str(tmp_path / "frpc" / "frpc_linux_amd64_v0.3")
    assert blocks.BINARY_PATH == tunneling.BINARY_PATH


def test_prepare_share_binary_keeps_local_folder_and_restores_exec_bit(tmp_path: Path) -> None:
    folder = tmp_path / "gradio" / "frpc"
    folder.mkdir(parents=True)
    tunneling = _fake_tunneling(folder)
    binary = Path(tunneling.BINARY_PATH)
    binary.write_bytes(b"#!/bin/sh\n")
    os.chmod(binary, stat.S_IRUSR | stat.S_IWUSR)
    assert folder_supports_executables(folder)
    assert prepare_share_binary(tunneling=tunneling, blocks_module=SimpleNamespace()) == folder
    assert os.access(binary, os.X_OK)


def test_require_share_url_is_loud() -> None:
    with pytest.raises(ShareLinkError, match="share 公网链接创建失败"):
        require_share_url(SimpleNamespace(share_url=None), share=True)
    assert require_share_url(SimpleNamespace(share_url="https://x.gradio.live"), share=True) == "https://x.gradio.live"
    assert require_share_url(SimpleNamespace(share_url=None), share=False) is None


# ============================================================ 4. review truncation


def _long_review_json(n: int) -> str:
    return json.dumps(
        {
            "overall_summary_zh": "整体表达流畅，时态需要加强。",
            "corrections": [
                {
                    "original": f"Yesterday I go to place {i}.",
                    "natural": f"Yesterday I went to place {i}.",
                    "category": "tense",
                    "explanation_zh": "过去的事情用过去式。",
                }
                for i in range(n)
            ],
            "next_practice_tips": ["多讲过去的经历", "练习追问", "跟读"],
        },
        ensure_ascii=False,
    )


def test_repair_truncated_json_keeps_complete_members() -> None:
    full = _long_review_json(7)
    truncated = full[: int(len(full) * 0.7)]  # cut inside the corrections list
    assert extract_json_object(full) is not None
    repaired = extract_json_object(truncated)
    assert repaired is not None
    assert repaired["overall_summary_zh"].startswith("整体表达流畅")
    assert 1 <= len(repaired["corrections"]) < 7
    assert all(c["natural"].startswith("Yesterday I went") for c in repaired["corrections"])
    assert repair_truncated_json('{"overall_summary_zh": "未闭合的字符串') is None


def test_review_budget_scales_with_mistakes() -> None:
    assert estimate_review_max_tokens(3, 0) == 2048
    assert estimate_review_max_tokens(12, 7) >= 2048
    assert estimate_review_max_tokens(40, 30) == 4096


def test_review_generator_passes_budget_and_never_leaks_raw_json() -> None:
    seen: dict = {}

    def gen(prompt: str, max_tokens: int = 1024) -> str:
        seen["max_tokens"] = max_tokens
        return '{"overall_summary_zh": '  # hopelessly truncated: nothing recoverable

    session = PracticeSession(mode="coach", scenario_key="free_talk", scenario_label="x")
    for i in range(8):
        session.add_turn("user", f"I go to school yesterday number {i}.")
        session.add_turn("assistant", "Oh nice, how was it?")
    for i in range(7):
        session.add_silent_note(ErrorItem(original=f"I go {i}", natural=f"I went {i}", category="tense", explanation_zh="过去式"))
    report = ReviewGenerator(gen).generate(session, save=False)
    assert seen["max_tokens"] >= 2048
    assert "{" not in report.overall_summary_zh
    assert '"overall_summary_zh"' not in report.markdown
    assert "7 处可优化表达" in report.overall_summary_zh or "可优化" in report.overall_summary_zh


def test_review_salvages_summary_from_broken_json_and_keeps_prose() -> None:
    session = PracticeSession(mode="coach", scenario_key="free_talk", scenario_label="x")
    session.add_turn("user", "I am agree with you.")
    broken = '{"overall_summary_zh": "你的表达很自然，注意 agree 的用法。", "corrections": [{"original": "I am agr'
    report = ReviewGenerator(lambda p: broken).generate(session, save=False)
    assert report.overall_summary_zh == "你的表达很自然，注意 agree 的用法。"
    prose = ReviewGenerator(lambda p: "整体不错，继续加油。").generate(session, save=False)
    assert prose.overall_summary_zh == "整体不错，继续加油。"
    assert looks_like_json_fragment('```json\n{"a": 1')
    assert looks_like_json_fragment('summary: "x", "corrections": [')
    assert not looks_like_json_fragment("整体不错，继续加油。")


def test_coach_review_uses_larger_budget_than_silent_notes() -> None:
    cfg = select_config(L4)

    class RecordingLLM(FakeLLM):
        def __init__(self) -> None:
            super().__init__([], silent_note_json='{"has_error": false, "items": []}')
            self.budgets: list[int] = []

        def complete(self, prompt, *, system_prompt=None, max_tokens=1024, temperature=0.2):
            self.budgets.append(max_tokens)
            return super().complete(prompt, max_tokens=max_tokens)

    llm = RecordingLLM()
    coach = CoachPipeline(cfg, llm=llm, stt=FakeSTT(), tts=FakeTTS())
    coach.session.add_turn("user", "I go to the gym yesterday.")
    coach.generate_review(save=False)
    assert llm.budgets[-1] >= 2048
    assert cfg.llm.n_ctx >= 8192  # L4 14B context fits prompt + long review


# ============================================================ 5. duplex reset


class FakeStreamingModule:
    """Enforces moshi's rule: streaming() can only be entered once until it is exited."""

    def __init__(self) -> None:
        self.streaming_state = None
        self.resets = 0

    def streaming(self, batch_size: int):
        assert self.streaming_state is None, "is already streaming!"
        self.streaming_state = batch_size
        module = self

        class _Stack:
            def close(self_inner) -> None:
                module.streaming_state = None

        return _Stack()

    def streaming_forever(self, batch_size: int) -> None:
        self.streaming(batch_size)

    def reset_streaming(self) -> None:
        if self.streaming_state is None:
            raise ValueError("wasn't streaming")
        self.resets += 1


def _engine_with_fakes(tmp_path: Path) -> tuple[MoshiDuplexEngine, FakeStreamingModule, FakeStreamingModule]:
    cfg = select_config(L4)
    engine = MoshiDuplexEngine(cfg.duplex, resolve_storage_paths(root_override=tmp_path))
    mimi, lm_gen = FakeStreamingModule(), FakeStreamingModule()
    engine._mimi, engine._lm, engine._lm_gen = mimi, object(), lm_gen
    engine._enter_streaming()  # what load() does
    return engine, mimi, lm_gen


def test_duplex_reset_stream_does_not_reenter_streaming(tmp_path: Path) -> None:
    engine, mimi, lm_gen = _engine_with_fakes(tmp_path)
    engine.timing.record(50.0)
    engine.reset_stream("tech_interview")
    engine.reset_stream("free_talk")
    assert mimi.resets == lm_gen.resets == 2
    assert mimi.streaming_state == 1 and lm_gen.streaming_state == 1
    assert engine.timing.total_frames == 0


def test_duplex_unload_exits_streaming_and_can_reenter(tmp_path: Path) -> None:
    engine, mimi, lm_gen = _engine_with_fakes(tmp_path)
    engine._exit_streaming()
    assert mimi.streaming_state is None and lm_gen.streaming_state is None
    engine._enter_streaming()  # e.g. load() after unload: must not assert
    assert mimi.streaming_state == 1


# ============================================================ 6. Moshi precision + realtime


def test_l4_and_bigger_default_to_bf16_with_realtime_note() -> None:
    l4 = select_config(L4)
    assert l4.duplex.repo_id == "kyutai/moshika-pytorch-bf16"
    assert l4.duplex.realtime_note and "A100/H100" in l4.duplex.realtime_note
    assert any("实时边缘" in w for w in l4.warnings)
    a100 = select_config(GPUInfo(name="NVIDIA A100-SXM4-40GB", vram_gb=40.0, tier=GPUTier.A100))
    assert a100.duplex.repo_id.endswith("-bf16") and a100.duplex.realtime_note is None


def test_q8_is_explicit_or_low_vram_fallback() -> None:
    forced = select_config(L4, duplex_precision="q8", moshi_voice="male")
    assert forced.duplex.repo_id == "kyutai/moshiko-pytorch-q8"
    assert "3.6" in (forced.duplex.realtime_note or "")
    assert "NO_CUDA_GRAPH" in (forced.duplex.realtime_note or "")
    small = select_config(GPUInfo(name="NVIDIA A10 (20GB)", vram_gb=20.0, tier=GPUTier.L4))
    assert small.duplex.repo_id.endswith("-q8")  # <22GB: Q8 is the low-VRAM fallback
    assert small.duplex.realtime_note
    assert select_config(L4, duplex_precision="nonsense").duplex.repo_id.endswith("-bf16")
    assert is_q8_checkpoint("kyutai/moshika-pytorch-q8") and not is_q8_checkpoint("kyutai/moshika-pytorch-bf16")


def test_fix_qlinear_scales_casts_bf16_back_to_float32() -> None:
    torch = pytest.importorskip("torch")
    from torch import nn

    class QLinearLike(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.weight_scb = nn.Parameter(torch.ones(4, dtype=torch.bfloat16), requires_grad=False)

    model = nn.Sequential(QLinearLike(), nn.Linear(2, 2), QLinearLike())
    assert fix_qlinear_scales(model) == 2
    assert all(m.weight_scb.dtype == torch.float32 for m in model if isinstance(m, QLinearLike))
    assert fix_qlinear_scales(model) == 0


def test_fix_qlinear_scales_duck_typed() -> None:
    class Data:
        def __init__(self, dtype: str) -> None:
            self.dtype = dtype

        def float(self) -> "Data":
            return Data("torch.float32")

    subs = [SimpleNamespace(weight_scb=SimpleNamespace(data=Data("torch.bfloat16"))), SimpleNamespace()]
    module = SimpleNamespace(modules=lambda: subs)
    assert fix_qlinear_scales(module) == 1
    assert subs[0].weight_scb.data.dtype == "torch.float32"
    assert fix_qlinear_scales(object()) == 0


def test_frame_timing_stats_flags_lagging_and_ok() -> None:
    assert FRAME_BUDGET_MS == pytest.approx(80.0)
    stats = FrameTimingStats(window=50, warmup_frames=3)
    for _ in range(3):
        stats.record(5000.0)  # warm-up (CUDA graph capture) is ignored
    assert stats.status == "warming"
    for _ in range(30):
        stats.record(292.0)  # the Q8-on-L4 measurement
    snap = stats.snapshot()
    assert snap["status"] == "lagging" and snap["over_budget_ratio"] == 1.0
    assert snap["rtf"] == pytest.approx(3.65, abs=0.01)
    assert "跟不上" in stats.summary_zh()

    fast = FrameTimingStats(window=50, warmup_frames=0)
    for v in np.linspace(40, 70, 40):
        fast.record(float(v))
    assert fast.status == "ok" and "正常" in fast.summary_zh()
    fast.reset()
    assert fast.total_frames == 0 and fast.status == "warming"


def test_q8_sets_no_cuda_graph_and_bf16_restores_graphs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_CUDA_GRAPH", raising=False)
    paths = resolve_storage_paths(root_override=tmp_path)
    engine = MoshiDuplexEngine(select_config(L4, duplex_precision="q8").duplex, paths)
    assert engine._configure_cuda_graph_env() is True
    assert os.environ["NO_CUDA_GRAPH"] == "1"
    engine.spec = select_config(L4).duplex  # switch to bf16 later in the same process
    assert engine._configure_cuda_graph_env() is False
    assert "NO_CUDA_GRAPH" not in os.environ

    monkeypatch.setenv("NO_CUDA_GRAPH", "1")  # user's own choice is never removed
    bf16 = MoshiDuplexEngine(select_config(L4).duplex, paths)
    bf16._configure_cuda_graph_env()
    assert os.environ["NO_CUDA_GRAPH"] == "1"


def test_duplex_perf_reaches_controller_and_api(tmp_path: Path) -> None:
    from oral_coach.avatar_app import AvatarController
    from oral_coach.coordinator import ModelCoordinator

    cfg = select_config(L4)
    paths = resolve_storage_paths(root_override=tmp_path / "root", create=True)
    coordinator = ModelCoordinator(cfg, paths, llm=FakeLLM([]), stt=FakeSTT(), tts=FakeTTS())
    ctl = AvatarController(coordinator)
    for _ in range(40):
        coordinator.duplex.timing.record(292.0)
    ctl.on_duplex_step()
    ev = ctl.bus.recent()[-1]
    assert ev["type"] == "duplex_perf" and ev["perf"]["status"] == "lagging"
    ctl.on_duplex_step()  # rate-limited: no second event right away
    assert ctl.bus.recent()[-1]["id"] == ev["id"]
    cfg_public = ctl.public_config()["duplex"]
    assert "实时边缘" in cfg_public["realtime_note"]
