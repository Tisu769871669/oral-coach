"""Run the avatar frontend locally with fake (CPU-only, no-download) backends.

Previews the full page without a GPU or any model weights: the fake LLM answers with
``[emotion]`` tags, the fake TTS produces a syllable-modulated tone (so lip sync moves)
and the fake Duplex engine echoes a tone plus text pieces.

    pip install "gradio>=5,<6" "fastrtc[vad]"   # once, in any venv
    python tools/dev_avatar_server.py --port 7861
    # open http://127.0.0.1:7861/avatar/

    # With the Live2D 小汐: download Cubism Core + model (+ 2048 phone textures) into a
    # throw-away storage root first (never into the repo):
    python tools/dev_avatar_server.py --root "$(mktemp -d)" --fetch-live2d
    # With 2D sprite packs (Maple / Sage / Iris): link <dir>/<id>/ into <root>/avatars2d/
    python tools/dev_avatar_server.py --avatars2d /path/to/packs   # or tests/fixtures/sprite2d

Never used on Colab; the notebook launches the real models.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from oral_coach.coordinator import ModelCoordinator  # noqa: E402
from oral_coach.duplex import DuplexAudioRecorder, FrameTimingStats  # noqa: E402
from oral_coach.gpu_config import GPUInfo, GPUTier, select_config  # noqa: E402
from oral_coach.paths import resolve_storage_paths  # noqa: E402
from oral_coach.stt import TranscriptSegment  # noqa: E402

SR = 24000


def fake_speech(text: str) -> np.ndarray:
    """~0.06 s per character of a tone with 4-5 Hz "syllable" amplitude modulation."""
    seconds = max(0.6, min(8.0, 0.06 * len(text)))
    t = np.arange(int(SR * seconds), dtype=np.float32) / SR
    carrier = 0.6 * np.sin(2 * np.pi * 220 * t) + 0.3 * np.sin(2 * np.pi * 880 * t + 0.4)
    envelope = np.clip(np.sin(2 * np.pi * 4.3 * t), 0, None) ** 0.7
    return (0.25 * carrier * envelope).astype(np.float32)


class FakeLLM:
    is_loaded = True
    load_seconds = 0.0  # --slow-llm: pretend the 9 GB GGUF takes a while (warm-up UI)
    REPLIES = [
        ["[happy] Oh, that sounds ", "really fun! ", "[thinking] Hmm, what made ", "you pick that one?"],
        ["[surprised] Wait, really? ", "That's amazing! ", "How did it go?"],
        ["[relaxed] Aw, that's nice to hear. ", "Tell me a bit more about it?"],
    ]

    def __init__(self) -> None:
        self._i = 0

    def load(self) -> None:
        if not self.is_loaded:
            time.sleep(self.load_seconds)
            self.is_loaded = True

    def unload(self) -> None: ...

    def stream_chat(self, messages, *, max_tokens=160, temperature=0.7) -> Iterator[str]:
        reply = self.REPLIES[self._i % len(self.REPLIES)]
        self._i += 1
        self.load()
        for piece in reply:
            time.sleep(0.05)
            yield piece

    def complete(self, prompt, *, system_prompt=None, max_tokens=1024, temperature=0.2) -> str:
        if "silent English speaking evaluator" in prompt:
            return '{"has_error": false, "items": []}'
        return (
            '{"overall_summary_zh": "（假后端）表达流畅，继续保持！", "corrections": [], '
            '"next_practice_tips": ["多用过去式讲故事", "练习追问", "尝试更长的句子"]}'
        )


class FakeSTT:
    is_loaded = True

    def load(self) -> None: ...

    def unload(self) -> None: ...

    def transcribe(self, audio, *, language="en") -> str:
        return "I went hiking with my friends last weekend."

    def transcribe_segments(self, audio, *, language="en"):
        return [TranscriptSegment(start=0.0, end=2.0, text=self.transcribe(audio))]


class FakeTTS:
    is_loaded = True

    def load(self) -> None: ...

    def unload(self) -> None: ...

    def synthesize(self, text, *, voice="af_heart", speed=1.0):
        return SR, fake_speech(text)

    def stream_synthesize(self, text, *, voice="af_heart", speed=1.0, chunk_samples=4800):
        pcm = fake_speech(text)
        for i in range(0, pcm.size, chunk_samples):
            yield SR, pcm[i : i + chunk_samples]


class FakeDuplex:
    """Answers every 80 ms frame with a modulated tone and occasionally a word."""

    def __init__(self) -> None:
        self._recorder = DuplexAudioRecorder()
        self.timing = FrameTimingStats(warmup_frames=2)
        self._loaded = False
        self._n = 0
        self._words = "Oh hey there how is your day going so far tell me".split()

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def recorder(self) -> DuplexAudioRecorder:
        return self._recorder

    def load(self) -> None:
        self._loaded = True

    def unload(self) -> None:
        self._loaded = False

    def reset_stream(self, scenario_key="free_talk") -> None:
        self._recorder.reset()
        self.timing.reset()

    def step_audio(self, audio_frame):
        self._n += 1
        self.timing.record(55.0 + 10.0 * np.sin(self._n / 7.0))  # pretend ~55-65 ms/frame
        t = (np.arange(1920, dtype=np.float32) + self._n * 1920) / SR
        env = np.clip(np.sin(2 * np.pi * 3.5 * t), 0, None)
        out = (0.2 * np.sin(2 * np.pi * 300 * t) * env).astype(np.float32)
        self._recorder.append_assistant(out)
        text = ""
        if self._n % 6 == 0:
            text = " " + self._words[(self._n // 6) % len(self._words)]
            self._recorder.append_assistant_text(text)
        return [(SR, out)], text


def build_fake_coordinator(root: Path) -> ModelCoordinator:
    config = select_config(GPUInfo(name="NVIDIA L4 (fake)", vram_gb=24.0, tier=GPUTier.L4))
    paths = resolve_storage_paths(root_override=root, create=True)
    return ModelCoordinator(
        config,
        paths,
        llm=FakeLLM(),
        stt=FakeSTT(),
        tts=FakeTTS(),
        duplex=FakeDuplex(),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=7861)
    parser.add_argument("--root", type=str, default="", help="storage root (default: temp dir)")
    parser.add_argument("--slow-llm", type=float, default=0.0, help="fake LLM load time in seconds (warm-up UI)")
    parser.add_argument(
        "--avatars2d",
        default="",
        help="directory holding 2D sprite packs <dir>/<id>/manifest.json; linked into <root>/avatars2d/",
    )
    parser.add_argument(
        "--fetch-live2d",
        action="store_true",
        help="download Live2D Cubism Core + the 小汐 model into <root> first (skips cached files)",
    )
    args = parser.parse_args()

    from oral_coach.avatar_app import launch_app

    root = Path(args.root) if args.root else Path(tempfile.mkdtemp(prefix="oral-coach-dev-"))
    if args.fetch_live2d:
        from oral_coach.live2d_assets import prepare_live2d_assets

        for line in prepare_live2d_assets(root).summary_lines_zh():
            print(line)
    if args.avatars2d:
        src = Path(args.avatars2d).expanduser().resolve()
        (root / "avatars2d").mkdir(parents=True, exist_ok=True)
        for pack in sorted(src.iterdir()):
            link = root / "avatars2d" / pack.name
            if (pack / "manifest.json").is_file() and not link.exists():
                link.symlink_to(pack, target_is_directory=True)
                print(f"2D 立绘素材包: {pack.name} -> {pack}")
    coordinator = build_fake_coordinator(root)
    if args.slow_llm > 0:
        coordinator.llm.is_loaded = False
        coordinator.llm.load_seconds = args.slow_llm
    launch_app(coordinator, share=False, server_port=args.port, block=True)


if __name__ == "__main__":
    main()
