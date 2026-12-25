"""Lazy-loaded LLM inference backend (llama-cpp-python GGUF) + streaming helpers."""

from __future__ import annotations

import gc
import threading
import re
from pathlib import Path
from typing import Iterator, Protocol

from oral_coach.emotion import remove_tag_like_brackets
from oral_coach.gpu_config import LLMSpec
from oral_coach.paths import StoragePaths

_ABBREVIATIONS = (
    "mr.",
    "mrs.",
    "ms.",
    "dr.",
    "prof.",
    "sr.",
    "jr.",
    "st.",
    "vs.",
    "e.g.",
    "i.e.",
    "u.s.",
    "u.k.",
    "etc.",
)

_MARKDOWN_CLEAN_RE = re.compile(r"[*_`#~]+")


class LLMBackend(Protocol):
    """Minimal protocol satisfied by real and mock LLM backends."""

    @property
    def is_loaded(self) -> bool: ...

    def load(self) -> None: ...

    def unload(self) -> None: ...

    def stream_chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int = 160,
        temperature: float = 0.7,
    ) -> Iterator[str]: ...

    def complete(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.2,
    ) -> str: ...


class ThinkTagFilter:
    """Streaming filter that strips `<think>...</think>` blocks across arbitrary chunks."""

    _OPEN = "<think>"
    _CLOSE = "</think>"

    def __init__(self) -> None:
        self._inside_think = False
        self._buffer = ""

    def feed(self, chunk: str) -> str:
        """Consume a streamed text delta and return only visible text outside <think>."""
        if not chunk:
            return ""
        self._buffer += chunk
        out: list[str] = []

        while self._buffer:
            lower = self._buffer.lower()
            if self._inside_think:
                close_idx = lower.find(self._CLOSE)
                if close_idx != -1:
                    self._buffer = self._buffer[close_idx + len(self._CLOSE) :]
                    self._inside_think = False
                    continue
                # Keep only a tail long enough to match a split </think> tag.
                keep = len(self._CLOSE) - 1
                if len(self._buffer) > keep:
                    self._buffer = self._buffer[-keep:]
                break
            else:
                open_idx = lower.find(self._OPEN)
                if open_idx != -1:
                    if open_idx > 0:
                        out.append(self._buffer[:open_idx])
                    self._buffer = self._buffer[open_idx + len(self._OPEN) :]
                    self._inside_think = True
                    continue
                # Check whether the buffer ends with a partial prefix of "<think>".
                partial_len = self._trailing_prefix_len(lower, self._OPEN)
                safe_end = len(self._buffer) - partial_len
                if safe_end > 0:
                    out.append(self._buffer[:safe_end])
                    self._buffer = self._buffer[safe_end:]
                break

        return "".join(out)

    def flush(self) -> str:
        """Flush any buffered non-thinking text at end of stream."""
        if self._inside_think:
            self._buffer = ""
            return ""
        remainder = self._buffer
        self._buffer = ""
        return remainder

    @staticmethod
    def _trailing_prefix_len(text: str, tag: str) -> int:
        max_k = min(len(text), len(tag) - 1)
        for k in range(max_k, 0, -1):
            if text.endswith(tag[:k]):
                return k
        return 0


class SentenceChunker:
    """Splits streamed LLM deltas into speakable sentence chunks for low-TTFA TTS."""

    def __init__(self, min_chars: int = 18) -> None:
        self._min_chars = min_chars
        self._buf = ""

    def feed(self, delta: str) -> list[str]:
        if not delta:
            return []
        self._buf += delta
        sentences: list[str] = []

        while True:
            split_idx = self._find_boundary(self._buf)
            if split_idx is None:
                break
            segment = sanitize_for_tts(self._buf[:split_idx])
            self._buf = self._buf[split_idx:].lstrip()
            if segment:
                sentences.append(segment)
        return sentences

    def flush(self) -> list[str]:
        tail = sanitize_for_tts(self._buf)
        self._buf = ""
        return [tail] if tail else []

    def _find_boundary(self, text: str) -> int | None:
        for i, ch in enumerate(text):
            if ch not in ".!?\n":
                continue
            if ch == "\n":
                if i >= self._min_chars:
                    return i + 1
                continue
            # Require trailing whitespace after punctuation so decimals/URLs/streamed tokens don't prematurely split.
            if i + 1 >= len(text) or not text[i + 1].isspace():
                continue
            prefix = text[: i + 1].strip()
            if len(prefix) < self._min_chars:
                continue
            lower_prefix = prefix.lower()
            if ch == "." and any(lower_prefix.endswith(abbr) for abbr in _ABBREVIATIONS):
                continue
            return i + 1
        return None


def sanitize_for_tts(text: str) -> str:
    """Strip markdown symbols, leftover ``[emotion]`` cues and excess whitespace before TTS."""
    cleaned = _MARKDOWN_CLEAN_RE.sub("", remove_tag_like_brackets(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


class LlamaCppLLM:
    """Lazy-loaded GGUF LLM powered by llama-cpp-python with Drive weight caching."""

    def __init__(
        self,
        spec: LLMSpec,
        paths: StoragePaths,
        *,
        hf_token: str | None = None,
        n_threads: int | None = None,
    ) -> None:
        self.spec = spec
        self.paths = paths
        self._hf_token = hf_token
        self._n_threads = n_threads
        self._model = None
        self._model_path: Path | None = None
        # The background warm-up (coordinator.start_coach_warmup) and the first Coach turn
        # may call load() at the same time: never build two copies of a 9 GB model.
        self._load_lock = threading.RLock()

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def ensure_downloaded(self) -> Path:
        """Download the GGUF file into Drive/HF cache if not already present."""
        if self._model_path is not None and self._model_path.exists():
            return self._model_path

        from oral_coach.hf_download import safe_hf_hub_download

        self.paths.ensure_dirs()
        # Drive FUSE: single-threaded symlink probe + EIO retries (see hf_download.py).
        local_file = safe_hf_hub_download(
            repo_id=self.spec.repo_id,
            filename=self.spec.filename,
            cache_dir=str(self.paths.hf_cache_dir / "hub"),
            token=self._hf_token,
        )
        self._model_path = Path(local_file)
        return self._model_path

    def load(self) -> None:
        """Load the GGUF checkpoint into GPU/CPU memory (thread-safe, idempotent)."""
        if self._model is not None:
            return
        with self._load_lock:
            if self._model is None:
                self._load_locked()

    def _load_locked(self) -> None:
        model_path = self.ensure_downloaded()
        from llama_cpp import Llama  # type: ignore[import-not-found]

        kwargs = {
            "model_path": str(model_path),
            "n_ctx": self.spec.n_ctx,
            "n_gpu_layers": self.spec.n_gpu_layers,
            "flash_attn": True,
            "verbose": False,
        }
        if self._n_threads is not None:
            kwargs["n_threads"] = self._n_threads

        try:
            self._model = Llama(**kwargs)
        except TypeError:
            # Older llama-cpp-python wheels may not support flash_attn kwarg.
            kwargs.pop("flash_attn", None)
            self._model = Llama(**kwargs)

    def unload(self) -> None:
        """Release the model and reclaim GPU VRAM (important before Duplex on L4)."""
        with self._load_lock:
            self._unload_locked()

    def _unload_locked(self) -> None:
        if self._model is not None:
            try:
                close_fn = getattr(self._model, "close", None)
                if callable(close_fn):
                    close_fn()
            except Exception:
                pass
            self._model = None
        gc.collect()
        try:
            import torch  # type: ignore[import-not-found]

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    def _prepare_messages(self, messages: list[dict[str, str]]) -> list[dict[str, str]]:
        """Append /no_think softly for Qwen3 models if thinking is disabled."""
        if not self.spec.disable_thinking or self.spec.family != "qwen":
            return list(messages)
        prepared = [dict(m) for m in messages]
        if prepared and prepared[0].get("role") == "system":
            if "/no_think" not in prepared[0]["content"]:
                prepared[0]["content"] = prepared[0]["content"].rstrip() + "\n/no_think"
        return prepared

    def stream_chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int = 160,
        temperature: float = 0.7,
    ) -> Iterator[str]:
        """Yield visible reply text deltas with <think> blocks stripped."""
        self.load()
        assert self._model is not None

        prepared = self._prepare_messages(messages)
        call_kwargs: dict[str, object] = {
            "messages": prepared,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": 0.9,
            "stream": True,
        }
        if self.spec.disable_thinking:
            call_kwargs["chat_template_kwargs"] = {"enable_thinking": False}

        try:
            stream = self._model.create_chat_completion(**call_kwargs)
        except TypeError:
            call_kwargs.pop("chat_template_kwargs", None)
            stream = self._model.create_chat_completion(**call_kwargs)

        think_filter = ThinkTagFilter()
        for event in stream:
            choices = event.get("choices") or []
            if not choices:
                continue
            delta = (choices[0].get("delta") or {}).get("content") or ""
            if not delta:
                continue
            visible = think_filter.feed(delta)
            if visible:
                yield visible
        tail = think_filter.flush()
        if tail:
            yield tail

    def complete(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.2,
    ) -> str:
        """Run a non-streaming completion (used for silent notes and end-of-session review)."""
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        max_tokens = self._fit_max_tokens(messages, max_tokens)
        return "".join(
            self.stream_chat(messages, max_tokens=max_tokens, temperature=temperature)
        ).strip()

    def _fit_max_tokens(self, messages: list[dict[str, str]], max_tokens: int) -> int:
        """Keep prompt + output inside n_ctx (long review prompts + 2-4k output budgets)."""
        self.load()
        model = self._model
        tokenize = getattr(model, "tokenize", None)
        if not callable(tokenize):
            return max_tokens
        try:
            text = "\n".join(m.get("content", "") for m in messages)
            prompt_tokens = len(tokenize(text.encode("utf-8"), add_bos=True)) + 48  # template slack
        except Exception:
            return max_tokens
        return int(max(256, min(max_tokens, self.spec.n_ctx - prompt_tokens)))
