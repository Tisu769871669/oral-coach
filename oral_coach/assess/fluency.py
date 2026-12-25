"""Fluency metrics from word timestamps (faster-whisper words or CTC-aligned words).

Pure CPU (stdlib + numpy). Input is a list of :class:`TimedWord` (``text``, ``start``,
``end`` in seconds, optional ASR ``probability``) and, optionally, the utterance audio
(16 kHz mono float) used to refine pauses with a simple energy VAD:

* ASR / CTC word boundaries are only accurate to ~0.1 s and CTC posteriors are "peaky",
  so a gap between two words is not necessarily silence. With audio we count as a pause
  only the longest low-energy stretch inside the gap.
* Whisper tends to drop "um"/"uh" from transcripts. A long gap that is *voiced* (energy
  above the silence threshold) but has no word in it is reported as an
  ``untranscribed_hesitation`` -- a probable filled pause.

Everything here is a heuristic; the definitions follow the usual L2 fluency measures
(speech rate, articulation rate, phonation-time ratio, mean length of run, silent /
filled pause frequency, repetitions and self-repairs). The 0-100 ``score`` is a
weighted heuristic, not trained; ``tools/bench_assess.py`` reports its correlation with
speechocean762's human fluency scores.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

import numpy as np

from oral_coach.assess.schema import clamp_score, r3


@dataclass(frozen=True)
class TimedWord:
    """One recognized / aligned word with timestamps in seconds."""

    text: str
    start: float
    end: float
    probability: float | None = None


FILLED_PAUSES = frozenset(
    {"um", "umm", "uhm", "uh", "uhh", "er", "erm", "ah", "ahh", "eh", "hmm", "hm", "mm", "mmm", "huh"}
)
# Discourse markers count as fillers only when used parenthetically (next to a comma, a
# pause or the utterance edge): "it was, like, huge" yes; "I like it" no.
DISCOURSE_MARKERS_1 = frozenset({"like", "basically", "actually", "literally", "well", "so", "okay", "ok", "right"})
DISCOURSE_MARKERS_2 = frozenset({("you", "know"), ("i", "mean"), ("kind", "of"), ("sort", "of")})
# Doubled words that are normal English, not disfluent repetitions.
LEGIT_DOUBLES = frozenset({"had", "that", "very", "really", "so", "no", "bye", "ha", "yeah", "yes", "long", "far", "many", "much"})
EDITING_TERMS_1 = frozenset({"sorry", "rather", "oops"})
EDITING_TERMS_2 = frozenset({("i", "mean"), ("no", "wait"), ("or", "rather"), ("i", "meant")})

_TOKEN_RE = re.compile(r"[^\w'\-]+", flags=re.UNICODE)
_VOWEL_GROUPS = re.compile(r"[aeiouy]+")


@dataclass(frozen=True)
class FluencyConfig:
    min_pause: float = 0.25  # silent pause threshold (s), common in L2 fluency research
    medium_pause: float = 0.5
    long_pause: float = 1.0
    hesitation_min_gap: float = 0.4  # voiced gap without a word -> probable "um"
    hesitation_min_voiced: float = 0.25
    frame_seconds: float = 0.02
    # Score shaping (heuristic, see module docstring).
    ideal_wpm: tuple[float, float] = (110.0, 170.0)
    zero_wpm: tuple[float, float] = (40.0, 260.0)
    good_mlr: float = 8.0
    min_words_for_score: int = 3


@dataclass
class _Token:
    raw: str
    norm: str
    start: float
    end: float
    punct_after: str
    probability: float | None
    fragment: bool = False
    filler: str | None = None  # "filled" | "marker"


@dataclass
class _Gap:
    after_index: int  # gap between token[after_index] and token[after_index + 1]
    start: float
    end: float
    pause: float  # silent pause length inside the gap (s)
    voiced: float  # voiced seconds inside the gap
    boundary: bool  # previous token ends a clause (punctuation)
    extra: dict[str, Any] = field(default_factory=dict)


def normalize_token(text: str) -> tuple[str, str, bool]:
    """``(normalized, trailing punctuation, is_fragment)`` for one ASR word."""
    raw = (text or "").strip()
    trailing = ""
    m = re.search(r"[\.,!?;:…—]+[\"')\]]*$", raw)
    if m:
        trailing = m.group(0)
        raw = raw[: m.start()]
    fragment = raw.endswith("-") and len(raw) > 1
    norm = _TOKEN_RE.sub("", raw.lower()).strip("-'")
    return norm, trailing, fragment


def estimate_syllables(word: str) -> int:
    """Rough syllable count from spelling (vowel groups, silent final e)."""
    w = re.sub(r"[^a-z]", "", (word or "").lower())
    if not w:
        return 0
    groups = len(_VOWEL_GROUPS.findall(w))
    if w.endswith("e") and not w.endswith(("le", "ee", "ye")) and groups > 1:
        groups -= 1
    return max(1, groups)


# ----------------------------------------------------------------------------- audio VAD


def frame_energy_db(audio: np.ndarray, sample_rate: int, frame_seconds: float = 0.02) -> np.ndarray:
    """Per-frame RMS level in dB (non-overlapping frames)."""
    x = np.asarray(audio, dtype=np.float32).reshape(-1)
    hop = max(1, int(round(sample_rate * frame_seconds)))
    n = x.size // hop
    if n == 0:
        return np.zeros(0, dtype=np.float32)
    frames = x[: n * hop].reshape(n, hop)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12)
    return (20.0 * np.log10(rms + 1e-9)).astype(np.float32)


def silence_mask(audio: np.ndarray, sample_rate: int, frame_seconds: float = 0.02) -> np.ndarray:
    """True for low-energy frames. Adaptive threshold between noise floor and speech level."""
    db = frame_energy_db(audio, sample_rate, frame_seconds)
    if db.size == 0:
        return np.zeros(0, dtype=bool)
    floor = float(np.percentile(db, 10))
    speech = float(np.percentile(db, 95))
    if speech - floor < 6.0:  # almost flat: all silence or all speech
        return np.full(db.shape, speech < -45.0, dtype=bool)
    threshold = floor + max(6.0, 0.3 * (speech - floor))
    return db < threshold


def _segment_stats(mask: np.ndarray, start: float, end: float, frame_seconds: float) -> tuple[float, float]:
    """(longest contiguous silence, voiced seconds) for ``[start, end)`` in a silence mask."""
    if mask.size == 0 or end <= start:
        return 0.0, 0.0
    a = max(0, int(np.floor(start / frame_seconds)))
    b = min(mask.size, int(np.ceil(end / frame_seconds)))
    if b <= a:
        return 0.0, 0.0
    seg = mask[a:b]
    longest = run = 0
    for silent in seg:
        run = run + 1 if silent else 0
        longest = max(longest, run)
    voiced = int((~seg).sum())
    return longest * frame_seconds, voiced * frame_seconds


# ----------------------------------------------------------------------------- tokens


def _tokens(words: Sequence[TimedWord]) -> list[_Token]:
    toks: list[_Token] = []
    for w in words:
        norm, punct, fragment = normalize_token(w.text)
        if not norm and not punct:
            continue
        if not norm:  # pure punctuation token: attach to the previous word
            if toks:
                toks[-1].punct_after += punct
            continue
        toks.append(
            _Token(
                raw=w.text.strip(),
                norm=norm,
                start=float(w.start),
                end=max(float(w.end), float(w.start)),
                punct_after=punct,
                probability=w.probability,
                fragment=fragment,
            )
        )
    return toks


def _is_break_before(toks: list[_Token], gaps: dict[int, _Gap], i: int, cfg: FluencyConfig) -> bool:
    if i == 0:
        return True
    prev = toks[i - 1]
    gap = gaps.get(i - 1)
    return bool(prev.punct_after.strip()) or (gap is not None and gap.pause >= cfg.min_pause)


def _is_break_after(toks: list[_Token], gaps: dict[int, _Gap], i: int, cfg: FluencyConfig) -> bool:
    if i >= len(toks) - 1:
        return True
    gap = gaps.get(i)
    return bool(toks[i].punct_after.strip()) or (gap is not None and gap.pause >= cfg.min_pause)


def _mark_fillers(toks: list[_Token], gaps: dict[int, _Gap], cfg: FluencyConfig) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        if t.norm in FILLED_PAUSES:
            t.filler = "filled"
            found.append({"text": t.norm, "start": r3(t.start), "kind": "filled_pause"})
            i += 1
            continue
        if i + 1 < len(toks) and (t.norm, toks[i + 1].norm) in DISCOURSE_MARKERS_2:
            if _is_break_before(toks, gaps, i, cfg) or _is_break_after(toks, gaps, i + 1, cfg):
                t.filler = toks[i + 1].filler = "marker"
                found.append({"text": f"{t.norm} {toks[i + 1].norm}", "start": r3(t.start), "kind": "discourse_marker"})
                i += 2
                continue
        if t.norm in DISCOURSE_MARKERS_1 and len(toks) > 1:
            before = _is_break_before(toks, gaps, i, cfg)
            after = _is_break_after(toks, gaps, i, cfg)
            # "like"/"so"/"well" are fillers when set off on both sides, or at the start
            # followed by a comma/pause ("So, ..." / "Well, ...").
            if (before and after) or (i == 0 and after and t.norm in {"so", "well", "okay", "ok", "like"}):
                t.filler = "marker"
                found.append({"text": t.norm, "start": r3(t.start), "kind": "discourse_marker"})
        i += 1
    return found


def _find_repetitions(content: list[tuple[int, _Token]]) -> tuple[list[dict[str, Any]], set[int]]:
    reps: list[dict[str, Any]] = []
    used: set[int] = set()
    norms = [t.norm for _, t in content]
    i = 0
    while i < len(content):
        matched = False
        for n in (3, 2, 1):
            if i + 2 * n > len(content):
                continue
            a, b = norms[i : i + n], norms[i + n : i + 2 * n]
            if a != b:
                continue
            if n == 1 and a[0] in LEGIT_DOUBLES:
                continue
            reps.append({"text": " ".join(a), "start": r3(content[i][1].start), "words": n})
            used.update(range(i, i + n))
            i += n  # the second copy may start another repetition ("I I I")
            matched = True
            break
        if not matched:
            i += 1
    return reps, used


def _find_self_corrections(
    toks: list[_Token],
    content: list[tuple[int, _Token]],
    gaps: dict[int, _Gap],
    repeated: set[int],
    cfg: FluencyConfig,
) -> list[dict[str, Any]]:
    repairs: list[dict[str, Any]] = []
    for t in toks:
        if t.fragment:
            repairs.append({"text": t.raw, "start": r3(t.start), "kind": "fragment"})
    for i, t in enumerate(toks):
        if i == 0 or t.filler:
            continue
        if t.norm in EDITING_TERMS_1:
            repairs.append({"text": t.norm, "start": r3(t.start), "kind": "editing_term"})
        elif i + 1 < len(toks) and (t.norm, toks[i + 1].norm) in EDITING_TERMS_2 and t.filler is None:
            repairs.append({"text": f"{t.norm} {toks[i + 1].norm}", "start": r3(t.start), "kind": "editing_term"})
    # Retracing with a change: "went to the, to a shop" -> "to" repeats, continuation differs,
    # and the restart follows a break (comma / pause).
    norms = [tok.norm for _, tok in content]
    for ci in range(len(content)):
        for d in (2, 3):
            cj = ci + d
            if cj + 1 >= len(content) or ci + 1 >= len(content):
                continue
            if ci in repeated or cj in repeated:
                continue
            if norms[ci] != norms[cj] or norms[ci + 1] == norms[cj + 1]:
                continue
            orig_j = content[cj][0]
            if not _is_break_before(toks, gaps, orig_j, cfg):
                continue
            repairs.append(
                {
                    "text": " ".join(norms[ci:cj]) + " → " + " ".join(norms[cj : cj + 2]),
                    "start": r3(content[ci][1].start),
                    "kind": "retrace",
                }
            )
            break
    repairs.sort(key=lambda r: r["start"] or 0.0)
    return repairs


# ----------------------------------------------------------------------------- scoring


def _ramp(x: float, zero: float, full: float) -> float:
    """0 at ``zero``, 1 at ``full`` (either direction), clamped."""
    if full == zero:
        return 1.0
    return float(min(1.0, max(0.0, (x - zero) / (full - zero))))


def fluency_score(metrics: dict[str, Any], cfg: FluencyConfig) -> float | None:
    if metrics["word_count"] < cfg.min_words_for_score or metrics["total_seconds"] <= 0:
        return None
    rate = metrics["articulation_wpm"] or 0.0
    lo, hi = cfg.ideal_wpm
    zlo, zhi = cfg.zero_wpm
    rate_c = _ramp(rate, zlo, lo) if rate < lo else _ramp(rate, zhi, hi) if rate > hi else 1.0
    pause_ratio = 1.0 - (metrics["phonation_time_ratio"] or 0.0)
    long_per_min = metrics["pauses"]["long_count"] * 60.0 / max(metrics["total_seconds"], 1.0)
    mid_ratio = metrics["pauses"]["mid_clause_count"] / max(1, metrics["word_count"] - 1)
    pause_c = 1.0 - min(1.0, 1.6 * max(0.0, pause_ratio - 0.1) + 0.06 * long_per_min + 1.2 * mid_ratio)
    mlr_c = _ramp(metrics["mean_length_of_run"] or 0.0, 1.0, cfg.good_mlr)
    disfl = (
        metrics["fillers"]["per_100_words"]
        + 100.0 * (len(metrics["repetitions"]) + len(metrics["self_corrections"])) / max(1, metrics["word_count"])
        + 100.0 * metrics["untranscribed_hesitations"]["count"] / max(1, metrics["word_count"])
    )
    disfl_c = 1.0 - min(1.0, disfl / 20.0)
    return 100.0 * (0.25 * rate_c + 0.30 * max(0.0, pause_c) + 0.20 * mlr_c + 0.25 * disfl_c)


def compute_fluency(
    words: Iterable[TimedWord],
    *,
    audio: np.ndarray | None = None,
    sample_rate: int = 16000,
    config: FluencyConfig | None = None,
) -> dict[str, Any]:
    """Fluency metrics for one utterance (see docs/scoring.md for every field)."""
    cfg = config or FluencyConfig()
    toks = _tokens(list(words))
    mask = (
        silence_mask(audio, sample_rate, cfg.frame_seconds)
        if audio is not None and np.asarray(audio).size
        else np.zeros(0, dtype=bool)
    )
    use_audio = mask.size > 0

    gaps: dict[int, _Gap] = {}
    for i in range(len(toks) - 1):
        a, b = toks[i].end, toks[i + 1].start
        raw = max(0.0, b - a)
        if use_audio:
            pause, voiced = _segment_stats(mask, a, b, cfg.frame_seconds)
        else:
            pause, voiced = raw, 0.0
        gaps[i] = _Gap(i, a, b, pause, voiced, boundary=bool(toks[i].punct_after.strip()))

    fillers = _mark_fillers(toks, gaps, cfg)
    content = [(i, t) for i, t in enumerate(toks) if t.filler is None and not t.fragment]
    repetitions, repeated = _find_repetitions(content)
    repairs = _find_self_corrections(toks, content, gaps, repeated, cfg)

    pauses = [g for g in gaps.values() if g.pause >= cfg.min_pause]
    hesitations = [
        g
        for g in gaps.values()
        if use_audio and (g.end - g.start) >= cfg.hesitation_min_gap and g.voiced >= cfg.hesitation_min_voiced
    ]

    word_count = len(content)
    if toks:
        t0, t1 = toks[0].start, toks[-1].end
    else:
        t0 = t1 = 0.0
    total = max(0.0, t1 - t0)
    pause_time = sum(g.pause for g in pauses)
    phonation = max(0.0, total - pause_time)
    syllables = sum(estimate_syllables(t.norm) for _, t in content)

    # Runs: stretches of content words between silent pauses / filled pauses.
    runs: list[int] = []
    run = 0
    for i, t in enumerate(toks):
        if t.filler == "filled":
            if run:
                runs.append(run)
            run = 0
        elif t.filler is None and not t.fragment:
            run += 1
        gap = gaps.get(i)
        if gap is not None and gap.pause >= cfg.min_pause:
            if run:
                runs.append(run)
            run = 0
    if run:
        runs.append(run)

    pause_lengths = [g.pause for g in pauses]
    metrics: dict[str, Any] = {
        "word_count": word_count,
        "token_count": len(toks),
        "total_seconds": r3(total),
        "phonation_seconds": r3(phonation),
        "phonation_time_ratio": r3(phonation / total) if total > 0 else None,
        "wpm": r3(word_count * 60.0 / total) if total > 0 else None,
        "articulation_wpm": r3(word_count * 60.0 / phonation) if phonation > 0 else None,
        "syllables_per_second": r3(syllables / phonation) if phonation > 0 else None,
        "mean_length_of_run": r3(sum(runs) / len(runs)) if runs else None,
        "longest_run": max(runs) if runs else 0,
        "pauses": {
            "count": len(pauses),
            "total_seconds": r3(pause_time),
            "mean_seconds": r3(pause_time / len(pauses)) if pauses else 0.0,
            "max_seconds": r3(max(pause_lengths)) if pause_lengths else 0.0,
            "short_count": sum(1 for p in pause_lengths if p < cfg.medium_pause),
            "medium_count": sum(1 for p in pause_lengths if cfg.medium_pause <= p < cfg.long_pause),
            "long_count": sum(1 for p in pause_lengths if p >= cfg.long_pause),
            "mid_clause_count": sum(1 for g in pauses if not g.boundary),
            "per_minute": r3(len(pauses) * 60.0 / total) if total > 0 else 0.0,
            "items": [
                {
                    "after_word": toks[g.after_index].norm,
                    "start": r3(g.start),
                    "seconds": r3(g.pause),
                    "mid_clause": not g.boundary,
                }
                for g in pauses
            ],
        },
        "fillers": {
            "count": len(fillers),
            "per_100_words": r3(100.0 * len(fillers) / max(1, word_count)),
            "items": fillers,
        },
        "untranscribed_hesitations": {
            "count": len(hesitations),
            "items": [{"start": r3(g.start), "seconds": r3(g.voiced)} for g in hesitations],
        },
        "repetitions": repetitions,
        "self_corrections": repairs,
        "pause_source": "audio+timestamps" if use_audio else "timestamps",
    }
    metrics["score"] = clamp_score(fluency_score(metrics, cfg))
    return metrics
