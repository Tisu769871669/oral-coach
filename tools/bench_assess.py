#!/usr/bin/env python3
"""Benchmark pronunciation + fluency assessment against speechocean762 human scores.

speechocean762 (Zhang et al., 2021; OpenSLR 101, CC BY 4.0; HF mirror
``mispeech/speechocean762``): 5000 read-aloud utterances by Mandarin L1 speakers with
expert scores at phone (0-2), word (0-10) and sentence level (accuracy / fluency /
prosody / total, 0-10). We run the scorer in ``read_aloud`` mode (the reference text is
known) and report:

* Pearson / Spearman correlation with the human scores (phone, word, sentence);
* speed: model forward ms, GOP ms, total ms per utterance, real-time factor;
* GPU memory: model weights + peak allocated during scoring (torch) and nvidia-smi delta.

Fit a calibration on the *train* split and evaluate it on *test*::

    python tools/bench_assess.py --split train --limit 600 --dump train.jsonl --fit-out calib.json
    python tools/bench_assess.py --split test --calibration calib.json --dump test.jsonl --json-out report.json
    # re-fit / re-evaluate offline (no model, seconds):
    python tools/bench_assess.py --from-dump train.jsonl --fit-out calib2.json
    python tools/bench_assess.py --from-dump test.jsonl --calibration calib2.json

On a GPU (an L4 takes about 3 minutes per split)::

    python tools/bench_assess.py --split test --limit 0 --device cuda \
        --models facebook/wav2vec2-lv-60-espeak-cv-ft facebook/wav2vec2-xlsr-53-espeak-cv-ft

``--limit 0`` = whole split (2500 utterances). Local CPU smoke: ``--limit 20``.
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oral_coach.assess.calibration import Calibration, load_calibration  # noqa: E402
from oral_coach.assess.dumps import read_records  # noqa: E402
from oral_coach.assess.gop import edit_alignment  # noqa: E402
from oral_coach.assess.phonemes import ARPABET_TO_IPA, arpabet_base  # noqa: E402

DATASET_REPO = "mispeech/speechocean762"
from oral_coach.assess.validation import verdict as _verdict  # noqa: E402

# espeak composite phones -> ARPAbet sequence (for lining up with the human labels)
_COMPOSITE = {
    "ɑːɹ": ("AA", "R"), "ɔːɹ": ("AO", "R"), "oːɹ": ("AO", "R"), "ɛɹ": ("EH", "R"), "ɪɹ": ("IH", "R"),
    "ʊɹ": ("UH", "R"), "aɪɚ": ("AY", "ER"), "aɪə": ("AY", "AH"), "iə": ("IY", "AH"), "əl": ("AH", "L"),
    "n̩": ("AH", "N"),
}
_IPA_TO_ARPA: dict[str, str] = {}
for _arpa, _ipas in ARPABET_TO_IPA.items():
    for _ipa in _ipas:
        _IPA_TO_ARPA.setdefault(_ipa, _arpa)


def ipa_to_arpa_seq(phone: str) -> tuple[str, ...]:
    if phone in _COMPOSITE:
        return _COMPOSITE[phone]
    return (_IPA_TO_ARPA.get(phone, phone),)


# ----------------------------------------------------------------------------- stats


def pearson(x: list[float], y: list[float]) -> float | None:
    if len(x) < 3:
        return None
    a = np.asarray(x, dtype=np.float64)
    b = np.asarray(y, dtype=np.float64)
    if a.std() == 0 or b.std() == 0:
        return None
    return float(np.corrcoef(a, b)[0, 1])


def _rank(v: np.ndarray) -> np.ndarray:
    order = v.argsort(kind="mergesort")
    ranks = np.empty(len(v), dtype=np.float64)
    ranks[order] = np.arange(len(v), dtype=np.float64)
    # average ties
    sorted_v = v[order]
    i = 0
    while i < len(v):
        j = i
        while j + 1 < len(v) and sorted_v[j + 1] == sorted_v[i]:
            j += 1
        if j > i:
            ranks[order[i : j + 1]] = (i + j) / 2.0
        i = j + 1
    return ranks


def spearman(x: list[float], y: list[float]) -> float | None:
    if len(x) < 3:
        return None
    return pearson(_rank(np.asarray(x, float)).tolist(), _rank(np.asarray(y, float)).tolist())


def isotonic(x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Pool-adjacent-violators: non-decreasing fit of y on x. Returns (x_sorted, y_fit)."""
    order = np.argsort(x, kind="mergesort")
    xs, ys = x[order].astype(float), y[order].astype(float)
    blocks: list[list[float]] = []  # [sum, count]
    for v in ys:
        blocks.append([v, 1.0])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            s, c = blocks.pop()
            blocks[-1][0] += s
            blocks[-1][1] += c
    fit = np.concatenate([np.full(int(c), s / c) for s, c in blocks])
    return xs, fit


def knots_from_isotonic(x: np.ndarray, y: np.ndarray, n: int = 12, lo: float = 0.0, hi: float = 1.0) -> list[list[float]]:
    xs, fit = isotonic(x, y)
    qs = np.unique(np.quantile(xs, np.linspace(0, 1, n)))
    knots = [[lo, float(fit[0])]]
    for q in qs:
        k = int(np.searchsorted(xs, q, side="right")) - 1
        k = min(max(k, 0), len(fit) - 1)
        knots.append([float(q), float(fit[k])])
    knots.append([hi, float(fit[-1])])
    # strictly increasing x, non-decreasing y
    out: list[list[float]] = []
    for kx, ky in sorted(knots):
        if out and kx <= out[-1][0]:
            out[-1][1] = max(out[-1][1], ky)
            continue
        out.append([round(kx, 4), round(max(ky, out[-1][1] if out else ky), 2)])
    return out


# ----------------------------------------------------------------------------- data


def dataset_file(split: str, data_dir: str | None) -> Path:
    if data_dir:
        p = Path(data_dir) / f"{split}.parquet"
        if p.is_file():
            return p
        cand = sorted(Path(data_dir).glob(f"{split}-*.parquet"))
        if cand:
            return cand[0]
    from huggingface_hub import hf_hub_download

    return Path(
        hf_hub_download(DATASET_REPO, f"data/{split}-00000-of-00001.parquet", repo_type="dataset")
    )


def iter_rows(path: Path, limit: int, offset: int = 0, stride: int = 1) -> Iterator[dict[str, Any]]:
    import pyarrow.parquet as pq

    n = 0
    idx = -1
    pf = pq.ParquetFile(str(path))
    for batch in pf.iter_batches(batch_size=64):
        for row in batch.to_pylist():
            idx += 1
            if idx < offset or (idx - offset) % stride:
                continue
            yield row
            n += 1
            if limit and n >= limit:
                return


def decode_audio(row: dict[str, Any]) -> tuple[int, np.ndarray]:
    import soundfile as sf

    audio = row["audio"]
    data, sr = sf.read(io.BytesIO(audio["bytes"]), dtype="float32")
    return int(sr), data


# ----------------------------------------------------------------------------- gpu


def nvidia_smi_used_mb() -> float | None:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"], text=True, timeout=10
        )
        return float(out.strip().splitlines()[0])
    except Exception:
        return None


# ----------------------------------------------------------------------------- run


def phone_labels(our_word: dict[str, Any], human_word: dict[str, Any]) -> list[float | None]:
    """Human phone accuracy (0-2) for each of *our* phonemes (mean over its ARPAbet parts), via
    edit-distance alignment of the ARPAbet sequences; ``None`` where nothing matched."""
    ours: list[tuple[str, int]] = []
    for k, ph in enumerate(our_word["phonemes"]):
        for arpa in ipa_to_arpa_seq(ph["ipa"]):
            ours.append((arpa, k))
    human = [arpabet_base(p) for p in human_word.get("phones") or []]
    acc = list(human_word.get("phones-accuracy") or [])
    got: dict[int, list[float]] = {}
    for i, j in edit_alignment([a for a, _ in ours], human):
        if i is None or j is None or j >= len(acc) or ours[i][0] != human[j]:
            continue
        got.setdefault(ours[i][1], []).append(float(acc[j]))
    return [round(sum(got[k]) / len(got[k]), 3) if k in got else None for k in range(len(our_word["phonemes"]))]


def phone_pairs(our_word: dict[str, Any], human_word: dict[str, Any]) -> list[tuple[float, float]]:
    """(our posterior, human phone accuracy 0-2) for aligned phones."""
    labels = phone_labels(our_word, human_word)
    return [(float(ph["posterior"]), lab) for ph, lab in zip(our_word["phonemes"], labels) if lab is not None]


def utterance_record(n: int, row: dict[str, Any], res: dict[str, Any]) -> dict[str, Any]:
    """Everything needed to re-score / re-fit offline (no audio, no model)."""
    hw = row.get("words") or []
    words = []
    if len(hw) == len(res["words"]):
        for ow, h in zip(res["words"], hw):
            words.append(
                {
                    "human": float(h["accuracy"]),
                    "posteriors": [float(p["posterior"]) for p in ow["phonemes"]],
                    "pairs": phone_pairs(ow, h),
                    # richer GOP features for fitting a small regressor later (GOPT-lite)
                    "feats": [[p["ipa"], p["posterior"], p["lpr"], p["lpp"], round((p["end"] or 0) - (p["start"] or 0), 3),
                               p["status"]] for p in ow["phonemes"]],
                    "human_phones": list(h.get("phones") or []),
                    "human_phone_acc": list(h.get("phones-accuracy") or []),
                    "phone_labels": phone_labels(ow, h),  # aligned to our phonemes (GOPT-lite targets)
                }
            )
    sc = res["scores"]
    return {
        "n": n,
        "text": row["text"],
        "audio_seconds": res["audio_seconds"],
        "timing_ms": res["timing_ms"],
        "human": {k: row.get(k) for k in ("accuracy", "fluency", "prosodic", "total", "completeness")},
        "fluency_score": sc.get("fluency"),
        "completeness": sc.get("completeness"),
        "word_count_match": len(hw) == len(res["words"]),
        "speaker": row.get("speaker"),
        "features": res.get("features"),  # oral_coach.assess.features (GOPT-lite inputs)
        "words": words,
        "warnings": res["warnings"],
    }


def evaluate(records: list[dict[str, Any]], cal: Calibration) -> dict[str, Any]:
    """Correlations with the human scores, re-scoring the dumped posteriors with ``cal``."""
    ph_x, ph_post, ph_y, w_x, w_y = [], [], [], [], []
    sent: dict[str, tuple[list[float], list[float]]] = {k: ([], []) for k in ("accuracy", "fluency", "total")}
    for rec in records:
        pairs_w = []
        for w in rec["words"]:
            scores = [cal.phone_score(p) for p in w["posteriors"]]
            ws = cal.word_score(scores)
            if ws is None:
                continue
            w_x.append(ws)
            w_y.append(w["human"])
            pairs_w.append((ws, float(len(scores))))
            for post, hy in w["pairs"]:
                ph_post.append(post)
                ph_x.append(cal.phone_score(post))
                ph_y.append(hy)
        if not pairs_w:
            continue
        acc = sum(v * k for v, k in pairs_w) / sum(k for _v, k in pairs_w)
        total = cal.total({"accuracy": acc, "fluency": rec["fluency_score"], "completeness": rec["completeness"]})
        hum = rec["human"]
        for key, ours in (("accuracy", acc), ("fluency", rec["fluency_score"]), ("total", total)):
            if ours is not None and hum.get(key) is not None:
                sent[key][0].append(float(ours))
                sent[key][1].append(float(hum[key]))
    return {
        "phone_posterior_pcc": pearson(ph_post, ph_y),
        "phone_score_pcc": pearson(ph_x, ph_y),
        "word_accuracy_pcc": pearson(w_x, w_y),
        "word_accuracy_spearman": spearman(w_x, w_y),
        "sentence_accuracy_pcc": pearson(*sent["accuracy"]),
        "sentence_accuracy_spearman": spearman(*sent["accuracy"]),
        "sentence_fluency_pcc": pearson(*sent["fluency"]),
        "sentence_total_pcc": pearson(*sent["total"]),
        "mean_sentence_accuracy_ours": round(float(np.mean(sent["accuracy"][0])), 1) if sent["accuracy"][0] else None,
        "mean_sentence_accuracy_human_x10": round(10 * float(np.mean(sent["accuracy"][1])), 1) if sent["accuracy"][1] else None,
        "n_phones": len(ph_y),
        "n_words": len(w_y),
        "n_utterances": len(sent["accuracy"][0]),
    }


def fit_calibration(
    records: list[dict[str, Any]],
    base: Calibration,
    *,
    fit_phone: bool,
    name: str,
    source: str,
    fit_word_map: bool = False,
) -> Calibration:
    """Fit the word aggregation (min-weight) on human word scores; optional monotone maps.

    By default only ``word_min_weight`` is fitted. speechocean762 raters give most phones
    and words full marks, so isotonic maps (``--fit-phone`` / ``--fit-word-map``) lift even
    clearly wrong phones to ~40-80/100 and compress the scale (on a 300-utterance train
    subset the word map pushed the mean sentence score to 92 vs 77 for humans and did not
    improve correlation) -- bad for feedback. Fitted maps are anchored at (0, 0) so silence
    / noise / a different sentence still scores near 0.
    """
    cal = Calibration.from_dict(base.to_dict())
    cal.name, cal.source = name, source
    if fit_phone:
        post = np.asarray([p for r in records for w in r["words"] for p, _ in w["pairs"]], float)
        hum = np.asarray([h for r in records for w in r["words"] for _, h in w["pairs"]], float) * 50.0
        if post.size:
            knots = knots_from_isotonic(post, hum, n=14)
            knots[0] = [0.0, 0.0]
            cal.phone_knots = knots
    per_word = [
        (np.asarray([cal.phone_score(p) for p in w["posteriors"]], float), w["human"])
        for r in records
        for w in r["words"]
        if w["posteriors"]
    ]
    best_w, best_r = cal.word_min_weight, -2.0
    for w in np.linspace(0.0, 0.8, 9):
        raws = [(1 - w) * sc.mean() + w * sc.min() for sc, _h in per_word]
        r = pearson(raws, [h for _s, h in per_word]) or -2.0
        if r > best_r:
            best_w, best_r = float(w), r
    cal.word_min_weight = round(best_w, 2)
    if per_word and fit_word_map:
        raws = np.asarray([(1 - best_w) * sc.mean() + best_w * sc.min() for sc, _h in per_word])
        hum = np.asarray([h * 10.0 for _s, h in per_word])
        knots = knots_from_isotonic(raws, hum, n=12, lo=0.0, hi=100.0)
        knots[0] = [0.0, 0.0]
        cal.word_knots = knots
    return cal


def validation_verdict(corr: dict[str, Any], split: str) -> dict[str, Any]:
    """Which score families may be shown (thresholds: oral_coach/assess/validation.py)."""
    metrics = dict(corr, phone_pcc=corr.get("phone_score_pcc"))  # the phone score that is displayed
    v = _verdict(metrics, split, int(corr.get("n_utterances") or 0))
    v["metrics"] = {k: (round(x, 4) if isinstance(x, float) else x) for k, x in metrics.items()}
    return v


def speed_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    def stat(key: str) -> dict[str, float | None]:
        vals = [r["timing_ms"].get(key) for r in records if r["timing_ms"].get(key) is not None]
        if not vals:
            return {"mean": None, "p50": None, "p95": None}
        arr = np.asarray(vals, dtype=float)
        return {"mean": round(float(arr.mean()), 1), "p50": round(float(np.percentile(arr, 50)), 1),
                "p95": round(float(np.percentile(arr, 95)), 1)}

    secs = [r["audio_seconds"] or 0.0 for r in records]
    total_ms = sum(r["timing_ms"].get("total", 0.0) for r in records)
    return {
        "speed_ms": {k: stat(k) for k in ("model", "gop", "fluency", "total")},
        "mean_audio_seconds": round(float(np.mean(secs)), 2) if secs else None,
        "rtf": round(total_ms / 1000.0 / max(sum(secs), 1e-6), 4) if secs else None,
    }


def run_model(args: argparse.Namespace, model_id: str, calibration: Calibration) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from oral_coach.assess.pronunciation import PhonemeCTCModel, PronunciationScorer

    used_before = nvidia_smi_used_mb()
    model = PhonemeCTCModel(model_id, device=args.device, cache_dir=args.cache_dir)
    t0 = time.perf_counter()
    model.load()
    load_s = time.perf_counter() - t0
    weights_mb = None
    torch = None
    try:
        import torch  # type: ignore[no-redef]

        if model.device == "cuda":
            torch.cuda.synchronize()
            weights_mb = torch.cuda.memory_allocated() / 2**20
            torch.cuda.reset_peak_memory_stats()
    except Exception:
        torch = None
    scorer = PronunciationScorer(model, calibration=calibration)
    for _ in range(3):  # warm-up (cuDNN autotune, espeak init)
        scorer.assess((16000, np.zeros(16000, np.float32)), reference_text="hello world", mode="read_aloud")

    records: list[dict[str, Any]] = []
    errors = 0
    path = dataset_file(args.split, args.data_dir)
    for n, row in enumerate(iter_rows(path, args.limit, args.offset, args.stride), start=1):
        try:
            res = scorer.assess(decode_audio(row), reference_text=row["text"], mode="read_aloud", utterance_id=str(n),
                                include_features=bool(args.dump))
        except Exception as exc:  # keep going, report at the end
            errors += 1
            print(f"[{n}] error: {exc}", file=sys.stderr)
            continue
        records.append(utterance_record(n, row, res))
        if n % 25 == 0:
            print(f"  {model_id}: {n} utterances, last {res['timing_ms'].get('total')} ms", file=sys.stderr)

    peak_mb = None
    if torch is not None and model.device == "cuda":
        peak_mb = torch.cuda.max_memory_allocated() / 2**20
    used_after = nvidia_smi_used_mb()
    report = {
        "model": model_id,
        "device": model.device,
        "split": args.split,
        "utterances": len(records),
        "errors": errors,
        "load_seconds": round(load_s, 2),
        **speed_stats(records),
        "gpu_memory_mb": {
            "weights_allocated": round(weights_mb, 1) if weights_mb is not None else None,
            "peak_allocated": round(peak_mb, 1) if peak_mb is not None else None,
            "nvidia_smi_delta": round(used_after - used_before, 1) if used_before is not None and used_after is not None else None,
        },
    }
    model.unload()
    return report, records


def finish_report(args: argparse.Namespace, report: dict[str, Any], records: list[dict[str, Any]],
                  calibration: Calibration, model_id: str) -> dict[str, Any]:
    report["calibration"] = calibration.name
    report["correlation"] = evaluate(records, calibration)
    verdict = validation_verdict(report["correlation"], getattr(args, "split", ""))
    report["validation"] = verdict
    if args.validate_out:
        cal = Calibration.from_dict(calibration.to_dict())
        cal.validated = verdict["pronunciation"]
        cal.validation = {**verdict, "model": model_id, "date": time.strftime("%Y-%m-%d")}
        Path(args.validate_out).write_text(json.dumps(cal.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"validated calibration ({verdict['pronunciation']}) written to {args.validate_out}", file=sys.stderr)
    if args.fit_out:
        fitted = fit_calibration(
            records, Calibration(), fit_phone=args.fit_phone, fit_word_map=args.fit_word_map,
            name=f"so762-{args.split}-{len(records)}utt-{Path(model_id).name}",
            source=f"tools/bench_assess.py --split {args.split} --limit {args.limit} --stride {args.stride} ({model_id})",
        )
        report["fitted_calibration"] = fitted.to_dict()
        report["correlation_with_fitted_calibration"] = evaluate(records, fitted)
        Path(args.fit_out).write_text(json.dumps(fitted.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"calibration written to {args.fit_out}", file=sys.stderr)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--split", default="test", choices=["train", "test"])
    ap.add_argument("--limit", type=int, default=50, help="utterances (0 = all 2500)")
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--stride", type=int, default=1, help="take every Nth utterance (spread speakers)")
    ap.add_argument("--models", nargs="+", default=["facebook/wav2vec2-lv-60-espeak-cv-ft"])
    ap.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    ap.add_argument("--data-dir", default=None, help="folder with train.parquet / test.parquet (else HF download)")
    ap.add_argument("--cache-dir", default=None, help="HF cache for the models")
    ap.add_argument("--calibration", default=None, help="calibration JSON (default: shipped)")
    ap.add_argument("--fit-out", default=None, help="fit a calibration on this split and write it here")
    ap.add_argument("--fit-phone", action="store_true", help="also fit the phone map (isotonic, anchored at 0)")
    ap.add_argument("--fit-word-map", action="store_true", help="also fit the word map (isotonic, anchored at 0)")
    ap.add_argument("--validate-out", default=None,
                    help="write the calibration with validated=true/false per the thresholds (test split, >=2000 utt)")
    ap.add_argument("--dump", default=None, help="write per-utterance records (JSONL) for offline re-fitting")
    ap.add_argument("--from-dump", default=None, help="evaluate / fit from a --dump file (no model, no audio)")
    ap.add_argument("--json-out", default=None)
    args = ap.parse_args(argv)

    calibration = load_calibration(args.calibration) if args.calibration else load_calibration()
    reports = []
    if args.from_dump:
        records = read_records(args.from_dump)
        rep = {"model": "(dump)", "dump": args.from_dump, "utterances": len(records), **speed_stats(records)}
        reports.append(finish_report(args, rep, records, calibration, "dump"))
    else:
        for model_id in args.models:
            rep, records = run_model(args, model_id, calibration)
            if args.dump:
                dump_path = Path(args.dump if len(args.models) == 1 else f"{args.dump}.{Path(model_id).name}")
                dump_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
                rep["dump"] = str(dump_path)
            reports.append(finish_report(args, rep, records, calibration, model_id))
    text = json.dumps(reports, indent=2, ensure_ascii=False)
    print(text)
    if args.json_out:
        Path(args.json_out).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
