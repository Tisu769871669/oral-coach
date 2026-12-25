"""GPU detection and VRAM-aware model/quantization selection for oral-coach.

Model metadata, licenses, and gated status verified against Hugging Face Hub API:
- Qwen3 GGUF (Qwen/Qwen3-{4B,14B,32B}-GGUF): Apache-2.0, ungated (default)
- Gemma 3 QAT GGUF (google/gemma-3-{4b,12b,27b}-it-qat-q4_0-gguf): Gemma Terms of Use, gated=manual
- Gemma 4 GGUF (unsloth/gemma-4-{E4B,12B,31B}-it-GGUF): Apache-2.0, ungated
- faster-whisper large-v3-turbo (deepdml/faster-whisper-large-v3-turbo-ct2): MIT, ungated
- Kokoro-82M ONNX (hexgrad/Kokoro-82M / kokoro-onnx): Apache-2.0, ungated
- Kyutai Moshi (kyutai/moshika-pytorch-{q8,bf16}): CC-BY-4.0, ungated
- NVIDIA PersonaPlex-7B (nvidia/personaplex-7b-v1): NVIDIA Open Model License, gated=auto
"""

from __future__ import annotations

import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable


class GPUTier(str, Enum):
    """Normalized Colab GPU tiers."""

    H100 = "H100"
    A100 = "A100"
    L4 = "L4"
    T4 = "T4"
    CPU = "CPU"


@dataclass(frozen=True)
class GPUInfo:
    """Hardware metadata for the detected accelerator (or CPU fallback)."""

    name: str
    vram_gb: float
    compute_capability: tuple[int, int] | None = None
    tier: GPUTier = GPUTier.CPU
    estimated_cu_per_hour: str = "0"


@dataclass(frozen=True)
class LLMSpec:
    """Selected LLM checkpoint and llama.cpp runtime settings."""

    family: str  # "qwen" | "gemma3" | "gemma4"
    repo_id: str
    filename: str
    quantization: str
    size_label: str
    approx_download_gb: float
    license_name: str
    gated: bool
    n_ctx: int = 4096
    n_gpu_layers: int = -1
    disable_thinking: bool = True
    fallback_notice: str | None = None


@dataclass(frozen=True)
class STTSpec:
    """Selected faster-whisper speech-to-text configuration."""

    model_id: str
    device: str  # "cuda" | "cpu"
    compute_type: str  # "float16" | "int8_float16" | "int8"
    license_name: str = "MIT"
    vad_filter: bool = True


@dataclass(frozen=True)
class TTSSpec:
    """Selected Kokoro-82M TTS configuration."""

    backend: str = "kokoro-onnx"
    model_repo: str = "hexgrad/Kokoro-82M"
    onnx_filename: str = "kokoro-v1.0.onnx"
    voices_filename: str = "voices-v1.0.bin"
    default_voice: str = "af_heart"
    sample_rate: int = 24000
    license_name: str = "Apache-2.0"


@dataclass(frozen=True)
class DuplexSpec:
    """Selected full-duplex speech model configuration."""

    enabled: bool
    backend: str  # "moshi" | "personaplex" | "disabled"
    repo_id: str | None
    quantization: str
    cpu_offload: bool
    license_name: str
    gated: bool
    disabled_reason: str | None = None
    fallback_notice: str | None = None
    voice_prompt: str | None = None
    realtime_note: str | None = None


@dataclass(frozen=True)
class RuntimeConfig:
    """Complete resolved runtime plan for Coach and Duplex modes."""

    gpu: GPUInfo
    llm: LLMSpec
    stt: STTSpec
    tts: TTSSpec
    duplex: DuplexSpec
    unload_on_mode_switch: bool
    warnings: tuple[str, ...] = field(default_factory=tuple)


# Access checker signature: (repo_id, filename, hf_token) -> (ok, reason)
AccessChecker = Callable[[str, str, str | None], tuple[bool, str]]

ESTIMATED_CU_PER_HOUR: dict[GPUTier, str] = {
    GPUTier.H100: "~18–22 CU/小时",
    GPUTier.A100: "~10.5–15 CU/小时",
    GPUTier.L4: "~3.0–4.8 CU/小时",
    GPUTier.T4: "~1.0–1.75 CU/小时",
    GPUTier.CPU: "0 GPU CU（纯 CPU）",
}


def classify_gpu_tier(name: str, vram_gb: float) -> GPUTier:
    """Classify a GPU into one of H100 / A100 / L4 / T4 / CPU."""
    lowered = (name or "").lower()
    if vram_gb <= 0 or lowered in ("", "cpu", "none"):
        return GPUTier.CPU
    if "h100" in lowered or "h200" in lowered or "b200" in lowered:
        return GPUTier.H100
    if "a100" in lowered:
        return GPUTier.A100
    if "l4" in lowered and "l40" not in lowered:
        return GPUTier.L4
    if "l40" in lowered:
        return GPUTier.A100
    if "t4" in lowered:
        return GPUTier.T4
    # Generic VRAM fallback for other NVIDIA GPUs (e.g., V100, A10G, RTX 4090)
    if vram_gb >= 70:
        return GPUTier.H100
    if vram_gb >= 36:
        return GPUTier.A100
    if vram_gb >= 20:
        return GPUTier.L4
    if vram_gb >= 12:
        return GPUTier.T4
    return GPUTier.CPU


def _gpu_info(name: str, vram_gb: float, cc: tuple[int, int] | None) -> GPUInfo:
    tier = classify_gpu_tier(name, vram_gb)
    return GPUInfo(
        name=name,
        vram_gb=vram_gb,
        compute_capability=cc,
        tier=tier,
        estimated_cu_per_hour=ESTIMATED_CU_PER_HOUR[tier],
    )


def parse_nvidia_smi_gpu(output: str) -> GPUInfo | None:
    """Parse ``nvidia-smi --query-gpu=name,memory.total[,compute_cap] --format=csv,noheader,nounits``."""
    lines = [line for line in (output or "").strip().splitlines() if line.strip()]
    if not lines:
        return None
    parts = [p.strip() for p in lines[0].split(",")]
    if len(parts) < 2:
        return None
    try:
        vram_gb = round(float(parts[1]) / 1024.0, 1)
    except ValueError:
        return None
    cc: tuple[int, int] | None = None
    if len(parts) >= 3:
        try:
            major, minor = parts[2].split(".")[:2]
            cc = (int(major), int(minor))
        except ValueError:
            cc = None
    return _gpu_info(parts[0], vram_gb, cc)


def _query_nvidia_smi(run: Callable[[list[str]], tuple[int, str]]) -> GPUInfo | None:
    for fields in ("name,memory.total,compute_cap", "name,memory.total"):
        try:
            code, out = run(["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"])
        except Exception:
            continue
        if code == 0:
            info = parse_nvidia_smi_gpu(out)
            if info is not None:
                return info
    return None


def _run_cmd(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
    return proc.returncode, proc.stdout


def detect_gpu(
    *,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[[list[str]], tuple[int, str]] = _run_cmd,
) -> GPUInfo:
    """Detect the NVIDIA GPU, preferring ``nvidia-smi`` over ``import torch``.

    Importing torch here would pin Colab's preinstalled torch (e.g. 2.14+cu130) in the
    kernel; cell 2 then installs moshi, which swaps the on-disk torch for 2.9+cu128, and
    the stale in-memory torch breaks CUDA libraries for faster-whisper/ctranslate2
    (``libcublas.so.12 is not found``) until the kernel restarts. torch is only used
    when ``nvidia-smi`` is not available.
    """
    if which("nvidia-smi"):
        info = _query_nvidia_smi(run)
        if info is not None:
            return info

    else:
        try:
            import torch  # type: ignore[import-not-found]

            if torch.cuda.is_available():
                props = torch.cuda.get_device_properties(0)
                return _gpu_info(
                    props.name,
                    round(props.total_memory / (1024**3), 1),
                    (int(props.major), int(props.minor)),
                )
        except Exception:
            pass

    return GPUInfo(
        name="CPU (No CUDA GPU detected)",
        vram_gb=0.0,
        compute_capability=None,
        tier=GPUTier.CPU,
        estimated_cu_per_hour=ESTIMATED_CU_PER_HOUR[GPUTier.CPU],
    )


def check_hf_repo_access(
    repo_id: str,
    filename: str = "config.json",
    hf_token: str | None = None,
    timeout: float = 8.0,
) -> tuple[bool, str]:
    """Verify whether a Hugging Face file can be accessed with the given token.

    Never includes the token in returned error strings.
    """
    url = f"https://huggingface.co/{repo_id}/resolve/main/{filename}"
    headers = {"User-Agent": "oral-coach/0.1"}
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, method="HEAD", headers=headers)
    try:
        resp = opener.open(req, timeout=timeout)
        if resp.status in (200, 301, 302, 307, 308):
            return True, "ok"
        return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 307, 308):
            return True, "ok"
        if exc.code == 401:
            return False, "需要有效的 HF_TOKEN（未授权 401）"
        if exc.code == 403:
            return False, "账号尚未在 Hugging Face 仓库页面接受模型许可（403）"
        return False, f"Hugging Face 访问失败（HTTP {exc.code}）"
    except Exception as exc:
        return False, f"网络校验失败：{type(exc).__name__}"


def _qwen_llm_for_gpu(gpu: GPUInfo) -> LLMSpec:
    """Select default ungated Apache-2.0 Qwen3 GGUF model by GPU tier and VRAM."""
    tier = gpu.tier
    if tier == GPUTier.H100 or (tier == GPUTier.A100 and gpu.vram_gb >= 70):
        return LLMSpec(
            family="qwen",
            repo_id="Qwen/Qwen3-32B-GGUF",
            filename="Qwen3-32B-Q8_0.gguf",
            quantization="Q8_0 (8-bit)",
            size_label="32B",
            approx_download_gb=32.4,
            license_name="Apache-2.0",
            gated=False,
            n_ctx=8192,
            n_gpu_layers=-1,
            disable_thinking=True,
        )
    if tier == GPUTier.A100:
        return LLMSpec(
            family="qwen",
            repo_id="Qwen/Qwen3-32B-GGUF",
            filename="Qwen3-32B-Q4_K_M.gguf",
            quantization="Q4_K_M (4-bit)",
            size_label="32B",
            approx_download_gb=18.4,
            license_name="Apache-2.0",
            gated=False,
            n_ctx=8192,
            n_gpu_layers=-1,
            disable_thinking=True,
        )
    if tier == GPUTier.L4:
        return LLMSpec(
            family="qwen",
            repo_id="Qwen/Qwen3-14B-GGUF",
            filename="Qwen3-14B-Q4_K_M.gguf",
            quantization="Q4_K_M (4-bit)",
            size_label="14B",
            approx_download_gb=8.4,
            license_name="Apache-2.0",
            gated=False,
            n_ctx=8192,  # long-session reviews need ~2-3k output tokens (+~1.3GB KV cache)
            n_gpu_layers=-1,
            disable_thinking=True,
        )
    if tier == GPUTier.T4:
        return LLMSpec(
            family="qwen",
            repo_id="Qwen/Qwen3-4B-GGUF",
            filename="Qwen3-4B-Q4_K_M.gguf",
            quantization="Q4_K_M (4-bit)",
            size_label="4B",
            approx_download_gb=2.3,
            license_name="Apache-2.0",
            gated=False,
            n_ctx=4096,
            n_gpu_layers=-1,
            disable_thinking=True,
        )
    return LLMSpec(
        family="qwen",
        repo_id="Qwen/Qwen3-4B-GGUF",
        filename="Qwen3-4B-Q4_K_M.gguf",
        quantization="Q4_K_M (CPU)",
        size_label="4B",
        approx_download_gb=2.3,
        license_name="Apache-2.0",
        gated=False,
        n_ctx=2048,
        n_gpu_layers=0,
        disable_thinking=True,
    )


def _gemma3_llm_for_gpu(gpu: GPUInfo) -> LLMSpec:
    """Optional gated Gemma 3 QAT GGUF model (requires HF_TOKEN + accepted license)."""
    tier = gpu.tier
    n_gpu_layers = 0 if tier == GPUTier.CPU else -1
    if tier in (GPUTier.H100, GPUTier.A100):
        return LLMSpec(
            family="gemma3",
            repo_id="google/gemma-3-27b-it-qat-q4_0-gguf",
            filename="gemma-3-27b-it-q4_0.gguf",
            quantization="QAT Q4_0 (4-bit)",
            size_label="27B",
            approx_download_gb=16.0,
            license_name="Gemma Terms of Use",
            gated=True,
            n_ctx=8192,
            n_gpu_layers=n_gpu_layers,
            disable_thinking=False,
        )
    if tier == GPUTier.L4:
        return LLMSpec(
            family="gemma3",
            repo_id="google/gemma-3-12b-it-qat-q4_0-gguf",
            filename="gemma-3-12b-it-q4_0.gguf",
            quantization="QAT Q4_0 (4-bit)",
            size_label="12B",
            approx_download_gb=7.5,
            license_name="Gemma Terms of Use",
            gated=True,
            n_ctx=4096,
            n_gpu_layers=n_gpu_layers,
            disable_thinking=False,
        )
    return LLMSpec(
        family="gemma3",
        repo_id="google/gemma-3-4b-it-qat-q4_0-gguf",
        filename="gemma-3-4b-it-q4_0.gguf",
        quantization="QAT Q4_0 (4-bit)",
        size_label="4B",
        approx_download_gb=2.6,
        license_name="Gemma Terms of Use",
        gated=True,
        n_ctx=4096 if tier == GPUTier.T4 else 2048,
        n_gpu_layers=n_gpu_layers,
        disable_thinking=False,
    )


def _gemma4_llm_for_gpu(gpu: GPUInfo) -> LLMSpec:
    """Optional Gemma 4 GGUF model (Apache-2.0, ungated; needs newer llama.cpp)."""
    tier = gpu.tier
    n_gpu_layers = 0 if tier == GPUTier.CPU else -1
    if tier == GPUTier.H100 or (tier == GPUTier.A100 and gpu.vram_gb >= 70):
        return LLMSpec(
            family="gemma4",
            repo_id="unsloth/gemma-4-31B-it-GGUF",
            filename="gemma-4-31B-it-Q8_0.gguf",
            quantization="Q8_0 (8-bit)",
            size_label="31B",
            approx_download_gb=30.4,
            license_name="Apache-2.0",
            gated=False,
            n_ctx=8192,
            n_gpu_layers=n_gpu_layers,
            disable_thinking=True,
        )
    if tier == GPUTier.A100:
        return LLMSpec(
            family="gemma4",
            repo_id="unsloth/gemma-4-31B-it-GGUF",
            filename="gemma-4-31B-it-Q4_K_M.gguf",
            quantization="Q4_K_M (4-bit)",
            size_label="31B",
            approx_download_gb=17.1,
            license_name="Apache-2.0",
            gated=False,
            n_ctx=8192,
            n_gpu_layers=n_gpu_layers,
            disable_thinking=True,
        )
    if tier == GPUTier.L4:
        return LLMSpec(
            family="gemma4",
            repo_id="unsloth/gemma-4-12B-it-GGUF",
            filename="gemma-4-12b-it-Q4_K_M.gguf",
            quantization="Q4_K_M (4-bit)",
            size_label="12B",
            approx_download_gb=6.6,
            license_name="Apache-2.0",
            gated=False,
            n_ctx=4096,
            n_gpu_layers=n_gpu_layers,
            disable_thinking=True,
        )
    return LLMSpec(
        family="gemma4",
        repo_id="unsloth/gemma-4-E4B-it-GGUF",
        filename="gemma-4-E4B-it-Q4_K_M.gguf",
        quantization="Q4_K_M (4-bit)",
        size_label="E4B",
        approx_download_gb=4.6,
        license_name="Apache-2.0",
        gated=False,
        n_ctx=4096 if tier == GPUTier.T4 else 2048,
        n_gpu_layers=n_gpu_layers,
        disable_thinking=True,
    )


def _resolve_llm(
    gpu: GPUInfo,
    *,
    prefer_llm: str,
    hf_token: str | None,
    access_checker: AccessChecker | None,
) -> LLMSpec:
    """Resolve LLM with automatic fallback to Qwen3 when gated access is unavailable."""
    choice = (prefer_llm or "qwen").strip().lower()
    default_qwen = _qwen_llm_for_gpu(gpu)

    if choice in ("qwen", "qwen3", "default"):
        return default_qwen

    if choice in ("gemma", "gemma3", "gemma-3"):
        candidate = _gemma3_llm_for_gpu(gpu)
        if not hf_token:
            return LLMSpec(
                **{
                    **default_qwen.__dict__,
                    "fallback_notice": (
                        f"已请求可选模型 {candidate.repo_id}（gated），但未检测到 Colab Secret "
                        "`HF_TOKEN`，已自动回退到零配置 Qwen3（Apache-2.0）。"
                    ),
                }
            )
        if access_checker is not None:
            ok, reason = access_checker(candidate.repo_id, candidate.filename, hf_token)
            if not ok:
                return LLMSpec(
                    **{
                        **default_qwen.__dict__,
                        "fallback_notice": (
                            f"无法访问 gated 模型 {candidate.repo_id}（{reason}），"
                            "已自动回退到零配置 Qwen3（Apache-2.0）。"
                        ),
                    }
                )
        return candidate

    if choice in ("gemma4", "gemma-4"):
        candidate = _gemma4_llm_for_gpu(gpu)
        if access_checker is not None:
            ok, reason = access_checker(candidate.repo_id, candidate.filename, hf_token)
            if not ok:
                return LLMSpec(
                    **{
                        **default_qwen.__dict__,
                        "fallback_notice": (
                            f"无法访问 {candidate.repo_id}（{reason}），已自动回退到 Qwen3。"
                        ),
                    }
                )
        return candidate

    return LLMSpec(
        **{
            **default_qwen.__dict__,
            "fallback_notice": f"未知的 LLM 系列 `{prefer_llm}`，已回退到默认 Qwen3。",
        }
    )


def _resolve_stt(gpu: GPUInfo) -> STTSpec:
    """Select faster-whisper model and compute precision for the detected GPU."""
    if gpu.tier in (GPUTier.H100, GPUTier.A100, GPUTier.L4):
        return STTSpec(
            model_id="deepdml/faster-whisper-large-v3-turbo-ct2",
            device="cuda",
            compute_type="float16",
            license_name="MIT",
            vad_filter=True,
        )
    if gpu.tier == GPUTier.T4:
        return STTSpec(
            model_id="deepdml/faster-whisper-large-v3-turbo-ct2",
            device="cuda",
            compute_type="int8_float16",
            license_name="MIT",
            vad_filter=True,
        )
    return STTSpec(
        model_id="Systran/faster-whisper-small.en",
        device="cpu",
        compute_type="int8",
        license_name="MIT",
        vad_filter=True,
    )


MOSHI_BF16_MIN_VRAM_GB = 22.0
MOSHI_L4_BF16_REALTIME_NOTE = (
    "L4 上 Moshi bf16 处于实时边缘：每 80ms 帧都要把约 15GB bf16 权重从显存读一遍，"
    "按 L4 约 300GB/s 带宽估算单帧 ≥50ms、实际约 60–90ms，不保证全程跟上；"
    "Duplex 页面会显示「实时性：正常/跟不上」，跟不上时建议换 A100/H100 再练 Duplex。"
)
MOSHI_Q8_REALTIME_NOTE = (
    "Moshi Q8（bitsandbytes int8）在 L4 上实测约 292ms/帧，约慢于实时 3.6 倍，仅供尝鲜；"
    "Q8 需关闭 CUDA Graph（已自动设置 NO_CUDA_GRAPH=1）。"
)


def _resolve_duplex(
    gpu: GPUInfo,
    *,
    prefer_duplex: str,
    moshi_voice: str,
    hf_token: str | None,
    access_checker: AccessChecker | None,
    duplex_precision: str = "auto",
) -> DuplexSpec:
    """Resolve Duplex mode config; automatically disabled on T4 and CPU."""
    if gpu.tier == GPUTier.T4:
        return DuplexSpec(
            enabled=False,
            backend="disabled",
            repo_id=None,
            quantization="N/A",
            cpu_offload=False,
            license_name="N/A",
            gated=False,
            disabled_reason=(
                "当前 GPU 为 T4（16GB 显存，Turing 架构缺少原生 BF16 张量核心且显存带宽偏低），"
                "无法稳定满足全双工模型（Moshi / PersonaPlex）12.5Hz 实时低延迟流式推理需求，"
                "已自动禁用 Duplex 模式。请先使用 Coach 模式，或在 Colab 切换至 L4 / A100 / H100 后开启 Duplex。"
            ),
        )
    if gpu.tier == GPUTier.CPU:
        return DuplexSpec(
            enabled=False,
            backend="disabled",
            repo_id=None,
            quantization="N/A",
            cpu_offload=False,
            license_name="N/A",
            gated=False,
            disabled_reason=(
                "未检测到可用 NVIDIA GPU（当前为纯 CPU 运行时），全双工语音模型无法在 CPU 上实时运行，"
                "已自动禁用 Duplex 模式。请在 Colab「代码执行程序 → 更改运行时类型」中切换至 L4 / A100 / H100。"
            ),
        )

    voice_slug = "moshiko" if (moshi_voice or "").strip().lower() == "male" else "moshika"
    precision = (duplex_precision or "auto").strip().lower()
    if precision not in ("auto", "bf16", "q8"):
        precision = "auto"
    if precision == "auto":
        # bf16 (~14.3GB + ~2GB KV/graphs) fits once Coach models are unloaded on >=22GB cards.
        # The Q8 (bitsandbytes int8) checkpoint measured 292 ms/frame on L4 (RTF 3.65x).
        # (Colab's L4 reports ~22.5 GiB; the name check guards against rounding quirks.)
        big_enough = (
            gpu.vram_gb >= MOSHI_BF16_MIN_VRAM_GB
            or gpu.tier in (GPUTier.A100, GPUTier.H100)
            or "L4" in (gpu.name or "").upper()
        )
        precision = "bf16" if big_enough else "q8"

    if precision == "q8":
        default_moshi = DuplexSpec(
            enabled=True,
            backend="moshi",
            repo_id=f"kyutai/{voice_slug}-pytorch-q8",
            quantization="Q8 (bitsandbytes int8, ~7.5GB, 无 CUDA Graph)",
            cpu_offload=False,
            license_name="CC-BY-4.0",
            gated=False,
            realtime_note=MOSHI_Q8_REALTIME_NOTE,
        )
    else:
        default_moshi = DuplexSpec(
            enabled=True,
            backend="moshi",
            repo_id=f"kyutai/{voice_slug}-pytorch-bf16",
            quantization="BF16 (~14.3GB, CUDA Graph)",
            cpu_offload=False,
            license_name="CC-BY-4.0",
            gated=False,
            realtime_note=MOSHI_L4_BF16_REALTIME_NOTE if gpu.tier == GPUTier.L4 else None,
        )

    choice = (prefer_duplex or "moshi").strip().lower()
    if choice in ("moshi", "kyutai", "default"):
        return default_moshi

    if choice in ("personaplex", "personaplex-7b", "nvidia"):
        repo_id = "nvidia/personaplex-7b-v1"
        if not hf_token:
            return DuplexSpec(
                **{
                    **default_moshi.__dict__,
                    "fallback_notice": (
                        f"已请求可选全双工模型 {repo_id}（gated），但未在 Colab Secrets 中检测到 "
                        "`HF_TOKEN`，已自动回退到免许可的 Kyutai Moshi（CC-BY-4.0）。"
                    ),
                }
            )
        if access_checker is not None:
            ok, reason = access_checker(repo_id, "config.json", hf_token)
            if not ok:
                return DuplexSpec(
                    **{
                        **default_moshi.__dict__,
                        "fallback_notice": (
                            f"无法访问 gated 模型 {repo_id}（{reason}），"
                            "已自动回退到 Kyutai Moshi（CC-BY-4.0）。"
                        ),
                    }
                )
        return DuplexSpec(
            enabled=True,
            backend="personaplex",
            repo_id=repo_id,
            quantization="BF16 (~15.6GB)" + (" + CPU Offload" if gpu.tier == GPUTier.L4 else ""),
            cpu_offload=(gpu.tier == GPUTier.L4),
            license_name="NVIDIA Open Model License",
            gated=True,
            voice_prompt="NATF2.pt",
        )

    return DuplexSpec(
        **{
            **default_moshi.__dict__,
            "fallback_notice": f"未知的 Duplex 后端 `{prefer_duplex}`，已回退到 Kyutai Moshi。",
        }
    )


def select_config(
    gpu: GPUInfo | None = None,
    *,
    prefer_llm: str = "qwen",
    prefer_duplex: str = "moshi",
    moshi_voice: str = "female",
    tts_voice: str = "af_heart",
    hf_token: str | None = None,
    access_checker: AccessChecker | None = None,
    duplex_precision: str = "auto",
) -> RuntimeConfig:
    """Build the full GPU-aware RuntimeConfig for Coach and Duplex modes."""
    resolved_gpu = gpu if gpu is not None else detect_gpu()
    # Ensure tier matches name/VRAM if caller manually constructed GPUInfo without setting tier.
    expected_tier = classify_gpu_tier(resolved_gpu.name, resolved_gpu.vram_gb)
    if resolved_gpu.tier != expected_tier and resolved_gpu.tier == GPUTier.CPU:
        resolved_gpu = GPUInfo(
            name=resolved_gpu.name,
            vram_gb=resolved_gpu.vram_gb,
            compute_capability=resolved_gpu.compute_capability,
            tier=expected_tier,
            estimated_cu_per_hour=ESTIMATED_CU_PER_HOUR[expected_tier],
        )

    llm = _resolve_llm(
        resolved_gpu,
        prefer_llm=prefer_llm,
        hf_token=hf_token,
        access_checker=access_checker,
    )
    stt = _resolve_stt(resolved_gpu)
    tts = TTSSpec(default_voice=tts_voice)
    duplex = _resolve_duplex(
        resolved_gpu,
        prefer_duplex=prefer_duplex,
        moshi_voice=moshi_voice,
        hf_token=hf_token,
        access_checker=access_checker,
        duplex_precision=duplex_precision,
    )

    warnings: list[str] = []
    if resolved_gpu.tier == GPUTier.CPU:
        warnings.append("未检测到 CUDA GPU，推理延迟会显著增加，建议在 Colab 中切换为 L4/A100/H100。")
    if llm.fallback_notice:
        warnings.append(llm.fallback_notice)
    if duplex.disabled_reason:
        warnings.append(duplex.disabled_reason)
    if duplex.fallback_notice:
        warnings.append(duplex.fallback_notice)
    if duplex.enabled and duplex.realtime_note:
        warnings.append(duplex.realtime_note)

    # On <= 48 GB GPUs (L4 24GB, A100 40GB), unload inactive mode models before switching
    # so Coach LLM + Whisper and Moshi never compete for VRAM.
    unload_on_mode_switch = resolved_gpu.vram_gb < 48.0

    return RuntimeConfig(
        gpu=resolved_gpu,
        llm=llm,
        stt=stt,
        tts=tts,
        duplex=duplex,
        unload_on_mode_switch=unload_on_mode_switch,
        warnings=tuple(warnings),
    )


def format_config_summary(config: RuntimeConfig, cache_root: str | None = None) -> str:
    """Format a human-readable Chinese summary of the selected hardware & model plan."""
    lines = [
        "================ oral-coach 运行配置 ================",
        f"GPU 检测     : {config.gpu.name} ({config.gpu.vram_gb:.1f} GB) -> 档位 [{config.gpu.tier.value}]",
        f"预估消耗     : {config.gpu.estimated_cu_per_hour}",
        f"对话/复盘 LLM: {config.llm.repo_id} / {config.llm.filename}",
        f"              尺寸={config.llm.size_label} | 量化={config.llm.quantization} | 许可={config.llm.license_name}",
        f"语音识别 STT : {config.stt.model_id} ({config.stt.device}, {config.stt.compute_type}, {config.stt.license_name})",
        f"语音合成 TTS : {config.tts.model_repo} ({config.tts.backend}, 默认音色={config.tts.default_voice}, {config.tts.license_name})",
    ]
    if config.duplex.enabled:
        lines.append(
            f"全双工 Duplex: 已启用 -> {config.duplex.repo_id} ({config.duplex.quantization}, {config.duplex.license_name})"
        )
    else:
        lines.append("全双工 Duplex: 已自动禁用")
    lines.append(
        f"显存切换策略 : {'切换模式时自动释放另一模式显存（防 OOM）' if config.unload_on_mode_switch else '大显存常驻（可秒切模式）'}"
    )
    if cache_root:
        lines.append(f"权重/复盘目录: {cache_root}")
    if config.warnings:
        lines.append("--------------------- 提示与说明 ---------------------")
        for item in config.warnings:
            lines.append(f"  - {item}")
    lines.append("=====================================================")
    return "\n".join(lines)
