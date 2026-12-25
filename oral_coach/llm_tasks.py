"""Small LLM tasks for v4: translation, "help me say", review extras (prompt_zh, grammar...).

Every function takes ``complete(prompt, max_tokens) -> str`` (the Coach pipeline's
``_complete_review_text``, which holds the LLM lock) so tests can pass a fake.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Sequence

from oral_coach.review import extract_json_object, strip_think_blocks

Complete = Callable[..., str]
_CJK = re.compile(r"[㐀-鿿]")


def _call(complete: Complete, prompt: str, max_tokens: int) -> str:
    return strip_think_blocks(complete(prompt, max_tokens=max_tokens) or "").strip()


def translate_to_zh(complete: Complete, text: str) -> str:
    text = (text or "").strip()[:500]
    if not text:
        return ""
    prompt = (
        "Translate the following spoken English into natural Simplified Chinese. "
        "Output ONLY the Chinese translation, no quotes, no notes.\n\n"
        f"English: {text}\nChinese:"
    )
    out = _call(complete, prompt, 200)
    out = out.splitlines()[0].strip().strip('"“”') if out else ""
    return out


def help_me_say(complete: Complete, text_zh: str, *, level: str = "B1") -> dict[str, Any]:
    """Chinese idea -> two English ways to say it (+ keywords)."""
    text_zh = (text_zh or "").strip()[:300]
    prompt = (
        "A Chinese learner of English (level " + level + ") wants to say the following in a casual conversation. "
        "Give two English versions: a simple one and a natural, idiomatic one, plus up to 3 useful key phrases "
        "with Chinese glosses. Return ONLY JSON: "
        '{"options":[{"level":"simple","en":"..."},{"level":"natural","en":"..."}],'
        '"keywords":[{"w":"...","zh":"..."}]}\n\n'
        f"What they want to say: {text_zh}"
    )
    data = extract_json_object(_call(complete, prompt, 300)) or {}
    options = []
    for opt in data.get("options") or []:
        if isinstance(opt, dict) and str(opt.get("en", "")).strip():
            lvl = str(opt.get("level") or ("simple" if not options else "natural"))
            options.append({"level": lvl if lvl in ("simple", "natural") else "natural", "en": str(opt["en"]).strip()})
    keywords = [
        {"w": str(k.get("w", "")).strip(), "zh": str(k.get("zh", "")).strip()}
        for k in (data.get("keywords") or [])
        if isinstance(k, dict) and str(k.get("w", "")).strip()
    ][:3]
    return {"zh": text_zh, "options": options[:2], "keywords": keywords}


def review_extras(
    complete: Complete,
    *,
    corrections: Sequence[dict[str, str]],
    user_lines: Sequence[str],
    level: str = "",
) -> dict[str, Any]:
    """``prompt_zh`` for each correction + LLM-estimated grammar / vocab (0-100) and CEFR."""
    items = "\n".join(f"{i + 1}. {c.get('natural') or c.get('original')}" for i, c in enumerate(corrections[:30]))
    sample = "\n".join(f"- {line}" for line in list(user_lines)[:40])
    prompt = (
        "You are an English speaking examiner. Part A: for each numbered English sentence give its natural "
        "Simplified Chinese meaning (this becomes the front of a flashcard). Part B: from the learner's lines, "
        "estimate grammar accuracy (0-100), vocabulary range (0-100) and CEFR level (A1..C2, may use +). "
        'Return ONLY JSON: {"prompt_zh":["..."],"grammar":0,"vocab":0,"cefr":"B1"}\n\n'
        f"Part A sentences:\n{items or '(none)'}\n\nPart B learner lines:\n{sample or '(none)'}"
    )
    data = extract_json_object(_call(complete, prompt, 120 + 60 * len(corrections))) or {}
    prompts = [str(x).strip() for x in (data.get("prompt_zh") or []) if isinstance(x, (str, int, float))]

    def score(v: Any) -> int | None:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return int(max(0, min(100, round(f))))

    cefr = str(data.get("cefr") or "").strip().upper()
    if not re.fullmatch(r"[ABC][12]\+?", cefr):
        cefr = ""
    return {
        "prompt_zh": [p if _CJK.search(p) else "" for p in prompts],
        "grammar": score(data.get("grammar")),
        "vocab": score(data.get("vocab")),
        "cefr": cefr or None,
    }
