"""Unit tests for GPU detection, VRAM-based model selection, and gated fallbacks."""

from __future__ import annotations

from oral_coach.gpu_config import (
    GPUInfo,
    GPUTier,
    classify_gpu_tier,
    format_config_summary,
    select_config,
)


def test_classify_gpu_tiers() -> None:
    assert classify_gpu_tier("NVIDIA H100 80GB HBM3", 80.0) == GPUTier.H100
    assert classify_gpu_tier("NVIDIA A100-SXM4-40GB", 40.0) == GPUTier.A100
    assert classify_gpu_tier("NVIDIA L4", 24.0) == GPUTier.L4
    assert classify_gpu_tier("Tesla T4", 15.0) == GPUTier.T4
    assert classify_gpu_tier("CPU", 0.0) == GPUTier.CPU
    # Unknown GPU name falls back cleanly to VRAM threshold.
    assert classify_gpu_tier("NVIDIA RTX 4090", 24.0) == GPUTier.L4
    assert classify_gpu_tier("NVIDIA Generic 48G", 48.0) == GPUTier.A100


def test_l4_default_config_selects_14b_qwen_and_bf16_moshi() -> None:
    gpu = GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4)
    cfg = select_config(gpu)

    assert cfg.llm.family == "qwen"
    assert cfg.llm.repo_id == "Qwen/Qwen3-14B-GGUF"
    assert cfg.llm.filename == "Qwen3-14B-Q4_K_M.gguf"
    assert cfg.llm.license_name == "Apache-2.0"
    assert cfg.llm.gated is False
    assert cfg.llm.n_gpu_layers == -1

    assert cfg.stt.device == "cuda"
    assert cfg.stt.compute_type == "float16"
    assert "large-v3-turbo" in cfg.stt.model_id

    assert cfg.tts.default_voice == "af_heart"
    assert cfg.tts.license_name == "Apache-2.0"

    assert cfg.duplex.enabled is True
    assert cfg.duplex.backend == "moshi"
    # v2 Colab run: Q8 measured 292 ms/frame on L4 -> bf16 is now the L4 default.
    assert cfg.duplex.repo_id == "kyutai/moshika-pytorch-bf16"
    assert cfg.duplex.cpu_offload is False
    assert cfg.duplex.license_name == "CC-BY-4.0"
    assert cfg.unload_on_mode_switch is True


def test_a100_40gb_and_h100_80gb_config_scaling() -> None:
    a100 = GPUInfo(name="NVIDIA A100-SXM4-40GB", vram_gb=40.0, tier=GPUTier.A100)
    cfg_a100 = select_config(a100)
    assert cfg_a100.llm.repo_id == "Qwen/Qwen3-32B-GGUF"
    assert cfg_a100.llm.filename == "Qwen3-32B-Q4_K_M.gguf"
    assert cfg_a100.duplex.enabled is True
    assert cfg_a100.duplex.repo_id == "kyutai/moshika-pytorch-bf16"
    assert cfg_a100.unload_on_mode_switch is True

    h100 = GPUInfo(name="NVIDIA H100 80GB HBM3", vram_gb=80.0, tier=GPUTier.H100)
    cfg_h100 = select_config(h100, moshi_voice="male")
    assert cfg_h100.llm.repo_id == "Qwen/Qwen3-32B-GGUF"
    assert cfg_h100.llm.filename == "Qwen3-32B-Q8_0.gguf"
    assert cfg_h100.duplex.enabled is True
    assert cfg_h100.duplex.repo_id == "kyutai/moshiko-pytorch-bf16"
    assert cfg_h100.unload_on_mode_switch is False


def test_t4_disables_duplex_with_clear_reason() -> None:
    t4 = GPUInfo(name="Tesla T4", vram_gb=15.0, tier=GPUTier.T4)
    cfg = select_config(t4)

    assert cfg.llm.repo_id == "Qwen/Qwen3-4B-GGUF"
    assert cfg.llm.filename == "Qwen3-4B-Q4_K_M.gguf"
    assert cfg.stt.compute_type == "int8_float16"
    assert cfg.duplex.enabled is False
    assert cfg.duplex.backend == "disabled"
    assert cfg.duplex.disabled_reason is not None
    assert "T4" in cfg.duplex.disabled_reason
    assert any("T4" in w for w in cfg.warnings)


def test_cpu_fallback_disables_duplex_and_uses_cpu_layers() -> None:
    cpu = GPUInfo(name="CPU", vram_gb=0.0, tier=GPUTier.CPU)
    cfg = select_config(cpu)

    assert cfg.llm.n_gpu_layers == 0
    assert cfg.stt.device == "cpu"
    assert cfg.stt.compute_type == "int8"
    assert cfg.duplex.enabled is False
    assert cfg.duplex.disabled_reason is not None
    assert "CPU" in cfg.duplex.disabled_reason


def test_gemma3_gated_fallback_and_opt_in() -> None:
    l4 = GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4)

    # 1) No token -> automatic fallback to Qwen3
    cfg_no_tok = select_config(l4, prefer_llm="gemma3", hf_token=None)
    assert cfg_no_tok.llm.family == "qwen"
    assert cfg_no_tok.llm.fallback_notice is not None
    assert "HF_TOKEN" in cfg_no_tok.llm.fallback_notice

    # 2) Token present but license not accepted (403) -> fallback to Qwen3
    cfg_denied = select_config(
        l4,
        prefer_llm="gemma3",
        hf_token="dummy-secret-value",
        access_checker=lambda repo, fn, tok: (False, "未接受许可 403"),
    )
    assert cfg_denied.llm.family == "qwen"
    assert cfg_denied.llm.fallback_notice is not None
    assert "dummy-secret-value" not in cfg_denied.llm.fallback_notice

    # 3) Token present and access granted -> Gemma 3 12B QAT GGUF enabled
    cfg_ok = select_config(
        l4,
        prefer_llm="gemma3",
        hf_token="dummy-secret-value",
        access_checker=lambda repo, fn, tok: (True, "ok"),
    )
    assert cfg_ok.llm.family == "gemma3"
    assert cfg_ok.llm.repo_id == "google/gemma-3-12b-it-qat-q4_0-gguf"
    assert cfg_ok.llm.gated is True


def test_gemma4_ungated_option() -> None:
    l4 = GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4)
    cfg = select_config(l4, prefer_llm="gemma4")
    assert cfg.llm.family == "gemma4"
    assert cfg.llm.repo_id == "unsloth/gemma-4-12B-it-GGUF"
    assert cfg.llm.license_name == "Apache-2.0"
    assert cfg.llm.gated is False


def test_personaplex_gated_fallback_and_cpu_offload_on_l4() -> None:
    l4 = GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4)
    a100 = GPUInfo(name="NVIDIA A100-SXM4-40GB", vram_gb=40.0, tier=GPUTier.A100)

    # Without token -> fallback to Moshi
    cfg_fb = select_config(l4, prefer_duplex="personaplex", hf_token=None)
    assert cfg_fb.duplex.backend == "moshi"
    assert cfg_fb.duplex.fallback_notice is not None

    # With token & access on L4 -> PersonaPlex with cpu_offload=True
    cfg_l4 = select_config(
        l4,
        prefer_duplex="personaplex",
        hf_token="dummy-tok",
        access_checker=lambda repo, fn, tok: (True, "ok"),
    )
    assert cfg_l4.duplex.backend == "personaplex"
    assert cfg_l4.duplex.repo_id == "nvidia/personaplex-7b-v1"
    assert cfg_l4.duplex.cpu_offload is True

    # With token & access on A100 -> PersonaPlex with cpu_offload=False
    cfg_a100 = select_config(
        a100,
        prefer_duplex="personaplex",
        hf_token="dummy-tok",
        access_checker=lambda repo, fn, tok: (True, "ok"),
    )
    assert cfg_a100.duplex.backend == "personaplex"
    assert cfg_a100.duplex.cpu_offload is False


def test_format_config_summary_readable_and_no_secret_leak() -> None:
    t4 = GPUInfo(name="Tesla T4", vram_gb=15.0, tier=GPUTier.T4)
    cfg = select_config(t4, prefer_llm="gemma3", hf_token=None)
    text = format_config_summary(cfg, cache_root="/content/drive/MyDrive/oral-coach")
    assert "Tesla T4" in text
    assert "Qwen/Qwen3-4B-GGUF" in text
    assert "已自动禁用" in text
    assert "/content/drive/MyDrive/oral-coach" in text
