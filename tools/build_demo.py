#!/usr/bin/env python3
"""Build ``demo/data/clips.json``: the recorded results the GPU-free demo plays back.

Nothing is made up here. For six utterances of the speechocean762 test split the GOP features
computed on an L4 (``eval/features/test.npz``) go through the same head and the same response
code path the engine uses; the expert scores come from the dataset. Runs in seconds on a CPU.

    python tools/build_demo.py
"""

from __future__ import annotations

import json
import sys
import wave
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oral_coach.assess.dumps import read_records  # noqa: E402
from oral_coach.assess.features import inventory_hash  # noqa: E402
from oral_coach.assess.head import load_head  # noqa: E402
from oral_coach.assess.phonemes import ARPABET_TO_IPA, EN_US_PHONES, split_words  # noqa: E402
from oral_coach.assess.schema import clamp_score  # noqa: E402
from oral_coach.assess.versions import SHIPPED_HEAD  # noqa: E402

PASS = 80
# Test-split row number (1-based) -> the sentence as we print and synthesise it. Six adult
# speakers, picked by hand to run from good to bad; the last one is a case the scorer gets wrong.
CLIPS = {
    1069: "Aim as high as you can.",
    543: "I now know the answers to those questions.",
    2426: "I would never have left.",
    372: "What is the best month of the year?",
    2349: "And I never thought a thing.",
    2415: "I put them back on and left.",
}

# What the experts wrote down as the sound actually said, from the dataset's "mispronunciations"
# (they only did so for clear errors): {row: {word: {phone position: ARPAbet heard, "" = nothing}}}.
EXPERT_HEARD = {
    2426: {"have": {2: "D"}},
    372: {"month": {1: "AO"}},
    2349: {"And": {1: ""}, "never": {1: "AA"}, "thing": {0: "S", 1: "AH"}},
    2415: {"put": {1: "AH"}},
}


def seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return round(w.getnframes() / w.getframerate(), 2)


def envelope(path: Path, bars: int = 40) -> list[float]:
    """Loudness per bar, 0-1: the waveforms on the page are drawn from the audio itself."""
    with wave.open(str(path), "rb") as w:
        x = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float64)
    rms = np.array([np.sqrt(np.mean(c**2)) for c in np.array_split(x, bars)])
    return [round(float(v), 2) for v in rms / rms.max()]


def clip(rec: dict[str, Any], text: str, head: Any) -> dict[str, Any]:
    f = rec["features"]
    pred = head.predict(f)
    names = split_words(text)
    assert [w.upper() for w in names] == [w.upper() for w in split_words(rec["text"])], (text, rec["text"])
    x = f["phone_feats"]
    words = []
    k = 0
    for i, (name, w) in enumerate(zip(names, rec["words"])):
        phones = []
        for pos, label in enumerate(w["phone_labels"]):
            arpa = EXPERT_HEARD.get(rec["n"], {}).get(name, {}).get(pos)
            # best local hypothesis: one of the phones, or "nothing there" (the last slot)
            best = int(np.argmax(x[k, : len(EN_US_PHONES) + 1]))
            phones.append({"ipa": EN_US_PHONES[f["phone_idx"][k]], "heard": EN_US_PHONES[best] if best < len(EN_US_PHONES) else "",
                           "status": f["statuses"][k], "score": clamp_score(pred["phone"][k]), "expert": label,
                           "expert_heard": arpa and ARPABET_TO_IPA[arpa][0] if arpa is not None else None})
            k += 1
        words.append({"w": name, "score": clamp_score(pred["word"][i]), "expert": w["human"], "phonemes": phones})
    u = f["utt_feats"]
    overall = clamp_score(pred["utt"]["total"])
    n, audio = rec["n"], ROOT / "demo" / "audio"
    return {
        "id": f"so762-{n}", "row": n, "text": text, "speaker": rec["speaker"], "age": rec["age"],
        "audio": f"learner-{n}.wav", "audio_s": seconds(audio / f"learner-{n}.wav"),
        "reference_audio": f"reference-{n}.wav", "reference_s": seconds(audio / f"reference-{n}.wav"),
        "wave": {"learner": envelope(audio / f"learner-{n}.wav"), "reference": envelope(audio / f"reference-{n}.wav")},
        "expert": {k: rec["human"][k] for k in ("accuracy", "fluency", "total")},
        "result": {
            "overall": overall, "accuracy": clamp_score(pred["utt"]["accuracy"]), "fluency": clamp_score(pred["utt"]["fluency"]),
            "completeness": clamp_score(rec["completeness"]), "wpm": round(u[1] * 100), "words": words,
            "validated": True, "validated_fluency": True, "srs": {"pass_threshold": PASS, "passed": overall >= PASS},
            "fluency_metrics": {"wpm": round(u[1] * 100), "long_pauses": int(u[5]), "mean_pause_s": round(u[6], 2)},
        },
    }


def main() -> int:
    head = load_head(ROOT / "eval" / "heads" / SHIPPED_HEAD)
    assert head.config["inventory_hash"] == inventory_hash(EN_US_PHONES)
    by_n = {r["n"]: r for r in read_records(ROOT / "eval" / "features" / "test.npz") if r["n"] in CLIPS}
    out = {
        "about": "Recorded results, no model runs in the demo. Features: L4 run of 2026-12-11; scores: eval/heads on those "
                 "features. Learner audio and expert scores: speechocean762 (CC BY 4.0). See demo/README.md.",
        "phoneme_model": head.config["phoneme_model"], "head": head.version,
        "clips": [clip(by_n[n], text, head) for n, text in CLIPS.items()],
    }
    path = ROOT / "demo" / "data" / "clips.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    for c in out["clips"]:
        r = c["result"]
        print(f"{c['id']:<12} machine {r['accuracy']:>3} / expert {c['expert']['accuracy'] * 10:>3.0f}  {c['text']}  "
              + " ".join(f"{w['w']}:{w['score']}/{w['expert']:.0f}" for w in r["words"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
