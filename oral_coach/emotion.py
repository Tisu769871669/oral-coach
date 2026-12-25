"""Emotion tag parsing for the avatar frontend.

In Coach mode the LLM is asked to prefix its spoken sentences with a short emotion
tag such as ``[happy]`` or ``[thinking]``. Those tags must never reach Kokoro TTS,
the live subtitles, or the saved transcript, but they are forwarded to the browser
as events so the VRM avatar can switch facial expression.

``EmotionTagParser`` works on streamed LLM deltas, so a tag may be split across
arbitrary chunk boundaries (``"[hap"`` + ``"py] Oh nice!"``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Union

# Canonical emotions understood by the frontend (see oral_coach/web/js/avatar.js).
EMOTIONS: tuple[str, ...] = (
    "neutral",
    "happy",
    "relaxed",
    "thinking",
    "surprised",
    "sad",
    "embarrassed",
    "speechless",
)
DEFAULT_EMOTION = "neutral"

# Loose synonyms LLMs tend to produce; mapped onto the canonical set above.
EMOTION_ALIASES: dict[str, str] = {
    "happy": "happy",
    "joy": "happy",
    "joyful": "happy",
    "excited": "happy",
    "cheerful": "happy",
    "smile": "happy",
    "smiling": "happy",
    "laugh": "happy",
    "laughs": "happy",
    "laughing": "happy",
    "giggle": "happy",
    "giggles": "happy",
    "playful": "happy",
    "fun": "relaxed",
    "relaxed": "relaxed",
    "calm": "relaxed",
    "gentle": "relaxed",
    "warm": "relaxed",
    "sleepy": "relaxed",
    "content": "relaxed",
    "thinking": "thinking",
    "think": "thinking",
    "thoughtful": "thinking",
    "curious": "thinking",
    "pondering": "thinking",
    "hmm": "thinking",
    "surprised": "surprised",
    "surprise": "surprised",
    "shocked": "surprised",
    "amazed": "surprised",
    "wow": "surprised",
    "sad": "sad",
    "sorrow": "sad",
    "upset": "sad",
    "sympathetic": "sad",
    "embarrassed": "embarrassed",
    "embarrassing": "embarrassed",
    "awkward": "embarrassed",
    "shy": "embarrassed",
    "flustered": "embarrassed",
    "blush": "embarrassed",
    "blushing": "embarrassed",
    "sheepish": "embarrassed",
    "oops": "embarrassed",
    "speechless": "speechless",
    "deadpan": "speechless",
    "unimpressed": "speechless",
    "dumbfounded": "speechless",
    "speechlessly": "speechless",
    "neutral": "neutral",
    "normal": "neutral",
}

# A bracketed token counts as a stage tag when it is short and word-like.
_MAX_TAG_BODY = 20
_TAG_BODY_RE = re.compile(r"[A-Za-z][A-Za-z _\-]{0,%d}" % (_MAX_TAG_BODY - 1))
_TAG_BODY_PARTIAL_RE = re.compile(r"(?:[A-Za-z][A-Za-z _\-]{0,%d})?" % (_MAX_TAG_BODY - 1))
_TAG_RE = re.compile(r"\[\s*([A-Za-z][A-Za-z _\-]{0,%d})\s*\]" % (_MAX_TAG_BODY - 1))


def normalize_emotion(label: str | None) -> str | None:
    """Map a raw tag body (``"Happy"``, ``"excited"``) to a canonical emotion, else None."""
    if not label:
        return None
    key = re.sub(r"[\s_\-]+", " ", label.strip().lower()).strip()
    if key in EMOTION_ALIASES:
        return EMOTION_ALIASES[key]
    # Accept multi-word tags whose first word is known, e.g. "happy smile".
    first = key.split(" ", 1)[0]
    return EMOTION_ALIASES.get(first)


@dataclass(frozen=True)
class EmotionMarker:
    """An emotion cue found in the stream at this position."""

    emotion: str


ParsedPiece = Union[str, EmotionMarker]


class EmotionTagParser:
    """Streaming filter that removes ``[tag]`` cues and reports known emotions in order.

    ``feed()`` returns a list mixing plain text pieces and :class:`EmotionMarker`
    objects, preserving their relative order. Unknown word-like tags (e.g.
    ``[laughs softly]`` that is not in the alias table, or ``[pause]``) are stripped
    silently. Brackets whose content is not tag-like (``[1, 2]``) pass through as text.
    """

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> list[ParsedPiece]:
        if not chunk:
            return []
        self._buf += chunk
        out: list[ParsedPiece] = []

        while self._buf:
            open_idx = self._buf.find("[")
            if open_idx == -1:
                out.append(self._buf)
                self._buf = ""
                break
            if open_idx > 0:
                out.append(self._buf[:open_idx])
                self._buf = self._buf[open_idx:]
                continue

            # Buffer now starts with "[".
            close_idx = self._buf.find("]", 1)
            if close_idx == -1:
                pending_body = self._buf[1:].strip()
                if len(self._buf) - 1 > _MAX_TAG_BODY + 4 or not _TAG_BODY_PARTIAL_RE.fullmatch(
                    pending_body
                ):
                    # Cannot become a tag: release the bracket as literal text.
                    out.append("[")
                    self._buf = self._buf[1:]
                    continue
                break  # Wait for more text to decide.

            body = self._buf[1:close_idx].strip()
            if _TAG_BODY_RE.fullmatch(body):
                emotion = normalize_emotion(body)
                if emotion is not None:
                    out.append(EmotionMarker(emotion))
                self._buf = self._buf[close_idx + 1 :]
                continue

            out.append("[")
            self._buf = self._buf[1:]

        return _merge_text(out)

    def flush(self) -> list[ParsedPiece]:
        """Release whatever is buffered at end of stream (an unterminated '[' is literal)."""
        tail = self._buf
        self._buf = ""
        return [tail] if tail else []


def _merge_text(pieces: list[ParsedPiece]) -> list[ParsedPiece]:
    merged: list[ParsedPiece] = []
    for piece in pieces:
        if isinstance(piece, str):
            if not piece:
                continue
            if merged and isinstance(merged[-1], str):
                merged[-1] = merged[-1] + piece
                continue
        merged.append(piece)
    return merged


def strip_emotion_tags(text: str) -> tuple[str, list[str]]:
    """Non-streaming helper: return (clean_text, emotions_in_order)."""
    parser = EmotionTagParser()
    pieces = parser.feed(text or "") + parser.flush()
    clean = "".join(p for p in pieces if isinstance(p, str))
    emotions = [p.emotion for p in pieces if isinstance(p, EmotionMarker)]
    return " ".join(clean.split()), emotions


def remove_tag_like_brackets(text: str) -> str:
    """Defensive regex scrub used right before TTS (drops any leftover ``[word]``)."""
    return _TAG_RE.sub("", text or "")
