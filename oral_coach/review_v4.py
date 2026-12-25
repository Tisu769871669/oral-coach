"""Session review JSON for v4 (``oral-coach.review.v1``, docs/protocol.md §7).

Pure function of already-collected data, so it is cheap to test: the transcript, the v3
:class:`~oral_coach.session.ReviewReport` (summary / corrections / tips / Markdown), the
per-turn assessments, the LLM extras (``prompt_zh``, grammar, vocab, CEFR) and the clip
ids of user recordings and native-speaker audio.
"""

from __future__ import annotations

import re
from typing import Any, Sequence

from oral_coach.review import normalize_category

REVIEW_SCHEMA = "oral-coach.review.v1"
_WORD = re.compile(r"[a-z']+")
_PLACEHOLDERS = {"sth", "sb", "doing", "something", "someone", "one's"}
_IRREGULAR = {
    "be": {"am", "is", "are", "was", "were", "been"}, "have": {"has", "had"}, "do": {"does", "did", "done"},
    "go": {"goes", "went", "gone"}, "make": {"made"}, "take": {"took", "taken"}, "get": {"got", "gotten"},
    "come": {"came"}, "give": {"gave", "given"}, "keep": {"kept"}, "find": {"found"}, "think": {"thought"},
    "catch": {"caught"}, "bring": {"brought"}, "say": {"said"}, "tell": {"told"}, "run": {"ran"},
    "pay": {"paid"}, "feel": {"felt"}, "leave": {"left"}, "meet": {"met"}, "spend": {"spent"}, "buy": {"bought"},
}


def _word_matches(token: str, word: str) -> bool:
    if token == word or token in _IRREGULAR.get(word, ()):
        return True
    stem = word[:-1] if len(word) > 4 and word.endswith("e") else word
    return len(word) > 2 and token.startswith(stem)


def target_used(expression: str, user_lines: Sequence[tuple[int, str]]) -> int | None:
    """``turn_index`` of the first user line that uses ``expression`` (content words, in order)."""
    exp = (expression or "").lower()
    words = [w for w in _WORD.findall(exp) if w not in _PLACEHOLDERS]
    if not words:
        return None
    for ti, line in user_lines:
        low = line.lower()
        if exp and exp in low:
            return ti
        toks = _WORD.findall(low)
        pos = 0
        for w in words:  # all content words, in order (allows inflection of the first verb)
            found = next((k for k in range(pos, len(toks)) if _word_matches(toks[k], w)), None)
            if found is None:
                break
            pos = found + 1
        else:
            return ti
    return None


def aggregate_fluency(assessments: Sequence[dict[str, Any]]) -> dict[str, Any]:
    words = 0
    seconds = 0.0
    phonation = 0.0
    long_pauses = 0
    pause_total = 0.0
    pause_count = 0
    longest = 0
    fillers: dict[str, int] = {}
    reps = repairs = 0
    for a in assessments:
        f = (a or {}).get("fluency") or {}
        if not f:
            continue
        words += int(f.get("word_count") or 0)
        seconds += float(f.get("total_seconds") or 0.0)
        phonation += float(f.get("phonation_seconds") or 0.0)
        p = f.get("pauses") or {}
        long_pauses += int(p.get("long_count") or 0)
        pause_total += float(p.get("total_seconds") or 0.0)
        pause_count += int(p.get("count") or 0)
        longest = max(longest, int(f.get("longest_run") or 0))
        for item in (f.get("fillers") or {}).get("items") or []:
            t = str(item.get("text", "")).strip()
            if t:
                fillers[t] = fillers.get(t, 0) + 1
        reps += len(f.get("repetitions") or [])
        repairs += len(f.get("self_corrections") or [])
    return {
        "wpm": round(words * 60.0 / seconds, 1) if seconds > 0 else None,
        "articulation_wpm": round(words * 60.0 / phonation, 1) if phonation > 0 else None,
        "pauses_gt1s": long_pauses,
        "avg_pause_s": round(pause_total / pause_count, 2) if pause_count else 0.0,
        "longest_run": longest,
        "fillers": [{"w": w, "n": n} for w, n in sorted(fillers.items(), key=lambda kv: -kv[1])],
        "repetitions": reps,
        "self_corrections": repairs,
    }


def _mean(values: Sequence[float]) -> float | None:
    vals = [float(v) for v in values if isinstance(v, (int, float))]
    return sum(vals) / len(vals) if vals else None


def build_review(
    *,
    session_id: str,
    engine_id: str,
    params: dict[str, Any],
    started_at: str,
    ended_at: str,
    duration_s: float,
    transcript: Sequence[dict[str, Any]],
    report: Any | None,
    corrections_turns: Sequence[int | None],
    assessments: dict[int, dict[str, Any]],
    extras: dict[str, Any] | None,
    native_clips: dict[int, str],
    user_clips: dict[int, str],
    targets: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """``corrections_turns[i]`` = user ``turn_index`` of ``report.corrections[i]`` (or None)."""
    extras = extras or {}
    user_lines = [(int(t.get("turn_index", -1)), str(t.get("text", ""))) for t in transcript if t.get("role") == "user"]
    word_count = sum(len(text.split()) for _ti, text in user_lines)
    ass_list = [assessments[k] for k in sorted(assessments)]
    pron_validated = bool(ass_list) and all(bool(a.get("validated")) for a in ass_list if a.get("words"))
    pron_validated = pron_validated and any(a.get("words") for a in ass_list)
    fluency_validated = bool(ass_list) and all(bool(a.get("validated_fluency")) for a in ass_list)
    pron = _mean([(a.get("scores") or {}).get("accuracy") for a in ass_list]) if pron_validated else None
    flu = _mean([(a.get("scores") or {}).get("fluency") for a in ass_list]) if fluency_validated else None
    grammar, vocab = extras.get("grammar"), extras.get("vocab")
    parts = [(0.4, pron), (0.3, grammar), (0.3, vocab)] if pron is not None else [(0.5, grammar), (0.5, vocab)]
    if flu is not None:
        parts.append((0.2, flu))
    den = sum(w for w, v in parts if v is not None)
    overall = round(sum(w * v for w, v in parts if v is not None) / den) if den else None

    sentences = []
    corrections = list(getattr(report, "corrections", []) or [])
    prompts = list(extras.get("prompt_zh") or [])
    for i, c in enumerate(corrections):
        ti = corrections_turns[i] if i < len(corrections_turns) else None
        words: list[dict[str, Any]] = []
        if pron_validated and ti is not None and ti in assessments:
            for w in assessments[ti].get("words") or []:
                if (w.get("score") or 100) < 70:
                    words.append({"w": w.get("w"), "start": w.get("start"), "end": w.get("end"), "score": w.get("score"),
                                  "phonemes": [{"ipa": p.get("ipa"), "heard": p.get("heard"), "score": p.get("score")}
                                               for p in w.get("phonemes") or [] if p.get("status") != "ok"]})
        sentences.append({
            "id": f"c{i + 1}",
            "turn_index": ti,
            "original": c.original,
            "natural": c.natural,
            "prompt_zh": prompts[i] if i < len(prompts) and prompts[i] else None,
            "categories": [normalize_category(c.category)],
            "explanation_zh": c.explanation_zh,
            "words": words,
            "pron_tips": {},
            "user_audio": user_clips.get(ti) if ti is not None else None,
            "native_audio": native_clips.get(i),
        })

    target_out = []
    for t in targets:
        ti = target_used(str(t.get("expression", "")), user_lines)
        target_out.append({"item_id": t.get("item_id"), "expression": t.get("expression"), "used": ti is not None,
                           "turn_index": ti})

    return {
        "schema": REVIEW_SCHEMA,
        "session_id": session_id,
        "engine_id": engine_id,
        "character": params.get("character"),
        "scenario": params.get("scenario"),
        "level": params.get("level"),
        "mode": params.get("mode", "coach"),
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_s": round(duration_s),
        "words": word_count,
        "turns": len(user_lines),
        "scores": {"overall": overall, "pron": round(pron) if pron is not None else None,
                   "fluency": round(flu) if flu is not None else None, "grammar": grammar, "vocab": vocab,
                   "cefr": extras.get("cefr")},
        "scores_estimated": {"grammar": grammar is not None, "vocab": vocab is not None, "cefr": extras.get("cefr") is not None},
        "pron_validated": pron_validated,
        "fluency_validated": fluency_validated,
        "ielts": None,
        "fluency": aggregate_fluency(ass_list),
        "summary_zh": getattr(report, "overall_summary_zh", "") if report is not None else "",
        "sentences": sentences,
        "targets": target_out,
        "tips_zh": list(getattr(report, "next_practice_tips", []) or []),
        "transcript": [dict(t) for t in transcript],
        "legacy_markdown": getattr(report, "markdown", "") if report is not None else "",
    }
