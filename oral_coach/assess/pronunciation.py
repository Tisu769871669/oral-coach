"""Phoneme-CTC pronunciation scoring: wav2vec2 phoneme recognizer + G2P + local CTC GOP.

Model: ``facebook/wav2vec2-lv-60-espeak-cv-ft`` (Apache-2.0; wav2vec2-large pretrained on
LibriLight-60k, fine-tuned on CommonVoice phonemes from espeak). Alternative with the same
interface: ``facebook/wav2vec2-xlsr-53-espeak-cv-ft`` (Apache-2.0, multilingual
pretraining). Choice and benchmark numbers: docs/evaluation.md.

``PronunciationScorer.assess()`` returns the per-utterance JSON (schema in docs/scoring.md).
Two modes:

* ``read_aloud`` -- the expected text is known (shadowing / read-aloud).
* ``free`` -- free conversation: the expected text is the ASR transcript. Words whose ASR
  confidence is low are scored but marked ``reliable: false`` and left out of the
  accuracy average; see docs/scoring.md.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from oral_coach.assess.calibration import Calibration, load_calibration
from oral_coach.assess.fluency import FILLED_PAUSES, TimedWord, compute_fluency, normalize_token
from oral_coach.assess.gop import DELETION, ctc_force_align, greedy_decode, local_gop
from oral_coach.assess.phonemes import EN_US_PHONES, EspeakG2P, accepted_variants, default_g2p, split_words
from oral_coach.assess.schema import (
    ASSESSMENT_SCHEMA,
    MODE_FREE,
    MODE_READ_ALOUD,
    PHONE_DELETED,
    PHONE_OK,
    PHONE_SUBSTITUTED,
    PHONE_WEAK,
    clamp_score,
    r3,
    weighted_mean,
)

from oral_coach.assess.versions import DEFAULT_PHONEME_MODEL  # noqa: F401  (re-exported)

ALT_PHONEME_MODEL = "facebook/wav2vec2-xlsr-53-espeak-cv-ft"
PHONEME_MODEL_LICENSE = "Apache-2.0"
PHONEME_MODEL_FILES = ("config.json", "preprocessor_config.json", "vocab.json", "pytorch_model.bin")
SAMPLE_RATE = 16000
ASR_RELIABLE_PROB = 0.5


def to_16k_mono(audio: Any) -> np.ndarray:
    """Accept ``(sample_rate, pcm)`` or a 16 kHz float array; return float32 mono 16 kHz."""
    if isinstance(audio, tuple) and len(audio) == 2:
        from oral_coach.stt import normalize_audio_for_whisper

        return normalize_audio_for_whisper(audio, target_sr=SAMPLE_RATE)
    return np.asarray(audio, dtype=np.float32).reshape(-1)


class PhonemeCTCModel:
    """Lazy wav2vec2 phoneme CTC model (transformers). fp16 on CUDA, fp32 on CPU."""

    frame_seconds = 0.02  # wav2vec2 conv stack stride = 320 samples at 16 kHz

    def __init__(
        self,
        model_id: str = DEFAULT_PHONEME_MODEL,
        *,
        device: str = "auto",
        cache_dir: str | Path | None = None,
        local_dir: str | Path | None = None,
    ) -> None:
        self.model_id = model_id
        self.device_pref = device
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.local_dir = Path(local_dir) if local_dir else None
        self._model = None
        self._torch = None
        self.device = "cpu"
        self.vocab: dict[str, int] = {}
        self.blank_id = 0
        self._lock = threading.Lock()

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def ensure_downloaded(self) -> Path:
        if self.local_dir and (self.local_dir / "config.json").is_file():
            return self.local_dir
        if Path(self.model_id).is_dir():
            return Path(self.model_id)
        from oral_coach.hf_download import safe_snapshot_download

        path = safe_snapshot_download(
            self.model_id,
            cache_dir=self.cache_dir,
            allow_patterns=list(PHONEME_MODEL_FILES),
        )
        self.local_dir = Path(path)
        return self.local_dir

    def load(self) -> None:
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            import torch  # type: ignore[import-not-found]
            from transformers import Wav2Vec2ForCTC  # type: ignore[import-not-found]

            path = self.ensure_downloaded()
            self.vocab = json.loads((path / "vocab.json").read_text(encoding="utf-8"))
            self.blank_id = int(self.vocab.get("<pad>", 0))
            use_cuda = self.device_pref in ("auto", "cuda") and torch.cuda.is_available()
            self.device = "cuda" if use_cuda else "cpu"
            dtype = torch.float16 if use_cuda else torch.float32
            model = Wav2Vec2ForCTC.from_pretrained(str(path), dtype=dtype)
            model.eval().to(self.device)
            self._torch = torch
            self._model = model

    def warmup(self) -> None:
        """Run one silent second through CTC, including the synchronous CPU readback."""
        self.log_probs(np.zeros(16_000, dtype=np.float32))

    def unload(self) -> None:
        with self._lock:
            self._model = None
            if self._torch is not None and self.device == "cuda":
                try:
                    self._torch.cuda.empty_cache()
                except Exception:
                    pass

    def log_probs(self, wave: np.ndarray) -> np.ndarray:
        """(T, V) natural-log posteriors for 16 kHz mono float audio."""
        self.load()
        torch = self._torch
        x = np.asarray(wave, dtype=np.float32).reshape(-1)
        x = (x - x.mean()) / (x.std() + 1e-7)  # Wav2Vec2FeatureExtractor(do_normalize=True)
        dtype = next(self._model.parameters()).dtype
        with torch.inference_mode():
            inp = torch.from_numpy(x).to(self.device, dtype=dtype).unsqueeze(0)
            logits = self._model(inp).logits[0].float()
            lp = torch.log_softmax(logits, dim=-1)
        return lp.cpu().numpy()


class PronunciationScorer:
    """Turns audio + expected text into the per-utterance assessment JSON."""

    def __init__(
        self,
        model: PhonemeCTCModel | Any,
        *,
        g2p: EspeakG2P | None = None,
        calibration: Calibration | None = None,
        asr_name: str = "",
        head: Any | None = None,
    ) -> None:
        self.model = model
        # GOPT-lite head (oral_coach.assess.head); only set when its test metrics passed the gate.
        self.head = head
        self.g2p = g2p or default_g2p()
        self.calibration = calibration or load_calibration()
        self.asr_name = asr_name
        self._candidates: list[int] | None = None
        self._id_to_phone: dict[int, str] = {}

    # -------------------------------------------------------------- helpers
    def _inventory(self) -> list[int]:
        if self._candidates is None:
            vocab = self.model.vocab
            self._id_to_phone = {int(i): p for p, i in vocab.items()}
            self._candidates = [int(vocab[p]) for p in EN_US_PHONES if p in vocab]
        return self._candidates

    def phone_name(self, pid: int) -> str:
        if pid == DELETION:
            return ""
        return self._id_to_phone.get(int(pid), "?")

    def _expected_words(
        self, reference_text: str, asr_words: Sequence[TimedWord] | None, mode: str
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        if mode == MODE_FREE and asr_words:
            for w in asr_words:
                norm, _p, fragment = normalize_token(w.text)
                if not norm or fragment or norm in FILLED_PAUSES:
                    continue
                items.append({"text": w.text.strip(" ,.!?;:"), "asr": w})
        else:
            items = [{"text": t, "asr": None} for t in split_words(reference_text)]
        phones = self.g2p.phonemize_words([it["text"] for it in items]) if items else []
        vocab = self.model.vocab
        for it, ph in zip(items, phones):
            ids, names, dropped = [], [], []
            for p in ph:
                if p in vocab:
                    ids.append(int(vocab[p]))
                    names.append(p)
                else:
                    dropped.append(p)
            it.update(phone_ids=ids, phones=names, dropped=dropped)
        return [it for it in items if it.get("phone_ids")]

    # ---------------------------------------------------------------- main
    def assess(
        self,
        audio: Any,
        *,
        reference_text: str = "",
        asr_words: Sequence[TimedWord] | None = None,
        mode: str = MODE_FREE,
        utterance_id: str = "",
        transcript: str = "",
        log_probs: np.ndarray | None = None,
        include_features: bool = False,
    ) -> dict[str, Any]:
        t_start = time.perf_counter()
        timing: dict[str, float] = {}
        warnings: list[str] = []
        wave = to_16k_mono(audio)
        mode = MODE_READ_ALOUD if mode == MODE_READ_ALOUD else MODE_FREE
        if mode == MODE_FREE and not reference_text:
            reference_text = transcript or " ".join(w.text for w in (asr_words or []))
        result: dict[str, Any] = {
            "schema": ASSESSMENT_SCHEMA,
            "utterance_id": utterance_id,
            "mode": mode,
            "reference_text": reference_text.strip(),
            "reference_source": "given" if mode == MODE_READ_ALOUD else "asr",
            "transcript": transcript.strip(),
            "audio_seconds": r3(wave.size / SAMPLE_RATE),
            "scores": {"total": None, "accuracy": None, "fluency": None, "completeness": None},
            "words": [],
            "fluency": None,
            "model": {
                "pronunciation": getattr(self.model, "model_id", ""),
                "pronunciation_license": PHONEME_MODEL_LICENSE,
                "g2p": self.g2p.name,
                "asr": self.asr_name,
                "device": getattr(self.model, "device", ""),
            },
            "calibration": self.calibration.name,
            "validated": bool(getattr(self.calibration, "validated", False)),
            "validated_fluency": bool((getattr(self.calibration, "validation", None) or {}).get("fluency", False)),
            "timing_ms": timing,
            "warnings": warnings,
        }

        if log_probs is None and hasattr(self.model, "load"):
            self.model.load()  # the vocabulary (needed for G2P -> ids) comes with the model
        t0 = time.perf_counter()
        items = self._expected_words(reference_text, asr_words, mode)
        timing["g2p"] = round(1000 * (time.perf_counter() - t0), 1)
        if not items:
            warnings.append("no_scorable_words")
            result["fluency"] = self._fluency(wave, asr_words, [], mode)
            result["scores"]["fluency"] = result["fluency"]["score"] if result["fluency"] else None
            timing["total"] = round(1000 * (time.perf_counter() - t_start), 1)
            return result
        for it in items:
            if it["dropped"]:
                warnings.append(f"g2p_phone_not_in_model:{it['text']}:{'/'.join(it['dropped'])}")

        t0 = time.perf_counter()
        lp = log_probs if log_probs is not None else self.model.log_probs(wave)
        timing["model"] = round(1000 * (time.perf_counter() - t0), 1)
        blank = int(getattr(self.model, "blank_id", 0))
        fs = float(getattr(self.model, "frame_seconds", 0.02))

        labels: list[int] = []
        owner: list[int] = []
        accepted: list[list[int]] = []
        vocab = self.model.vocab
        for wi, it in enumerate(items):
            labels.extend(it["phone_ids"])
            owner.extend([wi] * len(it["phone_ids"]))
            for ph in it["phones"]:
                accepted.append([int(vocab[v]) for v in accepted_variants(ph, word=it["text"]) if v in vocab])

        t0 = time.perf_counter()
        alignment = ctc_force_align(lp, labels, blank)
        if alignment is None:
            warnings.append("alignment_failed_audio_too_short")
            result["fluency"] = self._fluency(wave, asr_words, [], mode)
            result["scores"]["fluency"] = result["fluency"]["score"] if result["fluency"] else None
            timing["total"] = round(1000 * (time.perf_counter() - t_start), 1)
            return result
        gops = local_gop(lp, labels, blank, self._inventory(), alignment, accepted=accepted)
        timing["gop"] = round(1000 * (time.perf_counter() - t0), 1)
        decoded = greedy_decode(lp, blank, allowed=self._inventory())

        cal = self.calibration
        words_out: list[dict[str, Any]] = []
        word_weights: list[tuple[float, float]] = []
        missed = 0
        aligned_words: list[TimedWord] = []
        for wi, it in enumerate(items):
            idx = [k for k, o in enumerate(owner) if o == wi]
            phones_out = []
            scores = []
            deleted = 0
            for k in idx:
                g = gops[k]
                score = cal.phone_score(g.posterior)
                if g.actual == DELETION and not g.accepted_actual:
                    status = PHONE_DELETED
                    deleted += 1
                elif not g.accepted_actual:
                    status = PHONE_SUBSTITUTED
                elif g.posterior < cal.weak_posterior:
                    status = PHONE_WEAK
                else:
                    status = PHONE_OK
                scores.append(score)
                phones_out.append(
                    {
                        "ipa": self.phone_name(g.canonical),
                        "heard": self.phone_name(g.actual) if g.actual != DELETION else "",
                        "status": status,
                        "score": clamp_score(score),
                        "posterior": r3(g.posterior),
                        "lpr": r3(g.lpr),
                        "lpp": r3(g.lpp),
                        "start": r3(g.start_frame * fs),
                        "end": r3((g.end_frame + 1) * fs),
                        "alternatives": [
                            {"phone": self.phone_name(pid) or "∅", "p": r3(p)} for pid, p in g.alternatives
                        ],
                    }
                )
            w_start = gops[idx[0]].start_frame * fs
            w_end = (gops[idx[-1]].end_frame + 1) * fs
            heard = [
                self.phone_name(lab)
                for lab, a, b in decoded
                if a >= gops[idx[0]].start_frame - 1 and b <= gops[idx[-1]].end_frame + 1
            ]
            asr: TimedWord | None = it.get("asr")
            asr_prob = asr.probability if asr is not None else None
            reliable = asr_prob is None or asr_prob >= ASR_RELIABLE_PROB
            wscore = cal.word_score(scores)
            is_missed = len(idx) > 0 and deleted / len(idx) >= 0.6
            missed += int(is_missed)
            issues = [
                f"{p['ipa']}→{p['heard'] or '∅'}" for p in phones_out if p["status"] in (PHONE_SUBSTITUTED, PHONE_DELETED)
            ]
            words_out.append(
                {
                    "index": wi,
                    "w": it["text"],
                    "start": r3(w_start),
                    "end": r3(w_end),
                    "score": clamp_score(wscore),
                    "reliable": reliable,
                    "asr_confidence": r3(asr_prob) if asr_prob is not None else None,
                    "missed": is_missed,
                    "expected_phones": " ".join(it["phones"]),
                    "heard_phones": " ".join(heard),
                    "issues": issues,
                    "phonemes": phones_out,
                }
            )
            if reliable and wscore is not None:
                word_weights.append((wscore, float(len(idx))))
            aligned_words.append(TimedWord(it["text"], w_start, w_end, asr_prob))

        accuracy = weighted_mean(word_weights)
        completeness = None
        if mode == MODE_READ_ALOUD:
            completeness = 100.0 * (1.0 - missed / max(1, len(items)))
        t0 = time.perf_counter()
        fluency = self._fluency(wave, asr_words, aligned_words, mode)
        timing["fluency"] = round(1000 * (time.perf_counter() - t0), 1)
        result["words"] = words_out
        result["fluency"] = fluency
        flu_score = fluency["score"] if fluency else None
        result["scores"] = {
            "total": clamp_score(cal.total({"accuracy": accuracy, "fluency": flu_score, "completeness": completeness})),
            "accuracy": clamp_score(accuracy),
            "fluency": flu_score,
            "completeness": clamp_score(completeness),
        }
        if mode == MODE_FREE and any(not w["reliable"] for w in words_out):
            warnings.append("low_asr_confidence_words_excluded")
        if self.head is not None or include_features:
            from oral_coach.assess.features import build_features

            t0 = time.perf_counter()
            inv = self._inventory()
            features = build_features(
                gops=gops, owner=owner, statuses=[ph["status"] for w in words_out for ph in w["phonemes"]],
                inventory_ids=inv, inventory_names=[self.phone_name(i) for i in inv], frame_seconds=fs,
                fluency=fluency, audio_seconds=wave.size / SAMPLE_RATE, n_words=len(items),
            )
            if include_features:
                result["features"] = features
            if self.head is not None:
                self._apply_head(result, features, completeness)
            timing["head"] = round(1000 * (time.perf_counter() - t0), 1)
        timing["total"] = round(1000 * (time.perf_counter() - t_start), 1)
        return result

    def _apply_head(self, result: dict[str, Any], features: dict[str, Any], completeness: float | None) -> None:
        """Replace the GOP-calibration scores with the validated GOPT-lite head's scores."""
        if features.get("inventory_hash") != self.head.config.get("inventory_hash"):
            result["warnings"].append("head_inventory_mismatch")  # keep the GOP scores, validated=false
            return
        pred = self.head.predict(features)
        k = 0
        for w in result["words"]:
            for ph in w["phonemes"]:
                if k < len(pred["phone"]):
                    ph["score"] = clamp_score(pred["phone"][k])
                k += 1
            if w["index"] in pred["word"]:
                w["score"] = clamp_score(pred["word"][w["index"]])
        verdict = (getattr(self.head, "info", None) or {}).get("verdict") or {}
        utt = pred["utt"]
        scores = result["scores"]
        scores["accuracy"] = clamp_score(utt.get("accuracy"))
        if verdict.get("fluency"):
            scores["fluency"] = clamp_score(utt.get("fluency"))
        scores["total"] = clamp_score(utt.get("total"))
        scores["completeness"] = clamp_score(completeness)
        result["validated"] = bool(verdict.get("pronunciation"))
        result["validated_fluency"] = bool(verdict.get("fluency"))
        result["calibration"] = f"head:{getattr(self.head, 'version', '')}"

    @staticmethod
    def _fluency(
        wave: np.ndarray,
        asr_words: Sequence[TimedWord] | None,
        aligned_words: Sequence[TimedWord],
        mode: str,
    ) -> dict[str, Any] | None:
        # Free talk: ASR words keep fillers ("um") and punctuation; read-aloud: CTC-aligned
        # word times are tighter. The energy VAD refines pauses in both cases.
        words = list(asr_words) if (mode == MODE_FREE and asr_words) else list(aligned_words)
        if not words:
            return None
        return compute_fluency(words, audio=wave, sample_rate=SAMPLE_RATE)
