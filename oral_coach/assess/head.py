"""GOPT-lite scoring head: numpy inference + loading / validation from ``models/assess/``.

A tiny network trained by ``tools/train_assess_head.py`` on speechocean762 maps the GOP
features (:mod:`oral_coach.assess.features`) of one utterance to human-like scores:
phone accuracy, word accuracy and utterance accuracy / fluency / prosody / total.

Two architectures share the same heads (the trainer picks the better one on a dev split):

* ``mlp``          -- per-phone MLP;
* ``transformer``  -- GOPT-style pre-LN Transformer encoder over the phone sequence.

Layout on Drive (``oral-coach/models/assess/<version>/``)::

    head.npz       weights (numpy, loaded with allow_pickle=False)
    head.json      config: arch, dims, feature version, inventory hash, phoneme model, normalisation
    metrics.json   test-split metrics + sha256 of head.npz (+ dev metrics, training settings)
    report.md      human-readable report

A head is used only if the files are consistent (feature version, inventory, phoneme
model, weight hash) **and** its recorded test metrics pass
:func:`oral_coach.assess.validation.verdict` (re-checked here, the stored flag is not
trusted). Otherwise the scorer keeps the local-GOP scores with ``validated: false``.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np


UTT_TARGETS = ("accuracy", "fluency", "prosodic", "total")
MAX_HEAD_BYTES = 5 * 1024 * 1024


def _relu(x: np.ndarray) -> np.ndarray:
    return np.maximum(x, 0.0)


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-x))


def _layer_norm(x: np.ndarray, g: np.ndarray, b: np.ndarray, eps: float = 1e-5) -> np.ndarray:
    mu = x.mean(axis=-1, keepdims=True)
    var = ((x - mu) ** 2).mean(axis=-1, keepdims=True)
    return (x - mu) / np.sqrt(var + eps) * g + b


@dataclass
class HeadModel:
    config: dict[str, Any]
    weights: dict[str, np.ndarray]
    info: dict[str, Any] = field(default_factory=dict)

    @property
    def version(self) -> str:
        return str(self.config.get("version", ""))

    def _w(self, name: str) -> np.ndarray:
        return self.weights[name]

    def encode(self, phone_feats: np.ndarray, phone_idx: np.ndarray) -> np.ndarray:
        cfg = self.config
        x = (phone_feats - self._w("norm.phone_mean")) / self._w("norm.phone_std")
        emb = self._w("emb.weight")[np.clip(phone_idx, 0, emb_rows(self) - 1)]
        h = np.concatenate([x, emb], axis=-1) @ self._w("inp.weight").T + self._w("inp.bias")
        if cfg["arch"] == "mlp":
            h = _relu(h)
            h = _relu(h @ self._w("mlp.weight").T + self._w("mlp.bias"))
            return h
        pos = np.minimum(np.arange(h.shape[0]), self._w("pos.weight").shape[0] - 1)
        h = h + self._w("pos.weight")[pos]
        heads = int(cfg["heads"])
        d = h.shape[-1]
        hd = d // heads
        for li in range(int(cfg["layers"])):
            p = f"layers.{li}."
            a = _layer_norm(h, self._w(p + "ln1.weight"), self._w(p + "ln1.bias"))
            qkv = a @ self._w(p + "qkv.weight").T + self._w(p + "qkv.bias")
            q, k, v = np.split(qkv, 3, axis=-1)
            out = np.empty_like(q)
            for hh in range(heads):
                sl = slice(hh * hd, (hh + 1) * hd)
                att = (q[:, sl] @ k[:, sl].T) / math.sqrt(hd)
                att = att - att.max(axis=-1, keepdims=True)
                att = np.exp(att)
                att = att / att.sum(axis=-1, keepdims=True)
                out[:, sl] = att @ v[:, sl]
            h = h + out @ self._w(p + "proj.weight").T + self._w(p + "proj.bias")
            f = _layer_norm(h, self._w(p + "ln2.weight"), self._w(p + "ln2.bias"))
            f = _relu(f @ self._w(p + "ff1.weight").T + self._w(p + "ff1.bias"))
            h = h + f @ self._w(p + "ff2.weight").T + self._w(p + "ff2.bias")
        return _layer_norm(h, self._w("ln_f.weight"), self._w("ln_f.bias"))

    def predict(self, features: dict[str, Any]) -> dict[str, Any]:
        """Scores 0-100: ``{"phone": [...], "word": {word_idx: s}, "utt": {accuracy, fluency, prosodic, total}}``."""
        pf = np.asarray(features["phone_feats"], dtype=np.float64)
        if pf.ndim != 2 or pf.shape[0] == 0:
            return {"phone": [], "word": {}, "utt": {}}
        idx = np.asarray(features["phone_idx"], dtype=np.int64)
        words = np.asarray(features["word_idx"], dtype=np.int64)
        h = self.encode(pf, idx)
        phone = _sigmoid(h @ self._w("phone_head.weight").T + self._w("phone_head.bias"))[:, 0] * 100.0
        word_scores: dict[int, float] = {}
        for w in sorted(set(words.tolist())):
            m = h[words == w].mean(axis=0)
            z = _relu(m @ self._w("word_head1.weight").T + self._w("word_head1.bias"))
            word_scores[int(w)] = float(_sigmoid(z @ self._w("word_head2.weight").T + self._w("word_head2.bias"))[0] * 100.0)
        u = (np.asarray(features["utt_feats"], dtype=np.float64) - self._w("norm.utt_mean")) / self._w("norm.utt_std")
        pooled = np.concatenate([h.mean(axis=0), u])
        z = _relu(pooled @ self._w("utt_head1.weight").T + self._w("utt_head1.bias"))
        utt = _sigmoid(z @ self._w("utt_head2.weight").T + self._w("utt_head2.bias")) * 100.0
        return {
            "phone": phone.tolist(),
            "word": word_scores,
            "utt": {name: float(utt[i]) for i, name in enumerate(UTT_TARGETS)},
        }


def emb_rows(head: HeadModel) -> int:
    return int(head.weights["emb.weight"].shape[0])


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_head(directory: str | Path) -> HeadModel:
    d = Path(directory)
    config = json.loads((d / "head.json").read_text(encoding="utf-8"))
    npz = d / "head.npz"
    if npz.stat().st_size > MAX_HEAD_BYTES:
        raise ValueError("head.npz is larger than 5 MB")
    with np.load(npz, allow_pickle=False) as data:
        weights = {k: np.asarray(data[k], dtype=np.float64) for k in data.files}
    return HeadModel(config=config, weights=weights)


def check_head_dir(
    directory: str | Path,
    *,
    phoneme_model: str,
    inventory_hash: str | None = None,
) -> tuple[HeadModel | None, dict[str, Any]]:
    """Load + validate one ``<version>/`` directory. Returns ``(head or None, info)``.

    The metadata checks are :func:`oral_coach.assess.gate.inspect_head_dir` (shared with the
    ``ORAL_ASSESS=auto`` decision, which runs before numpy is installed).
    """
    from oral_coach.assess.gate import inspect_head_dir

    d = Path(directory)
    info = inspect_head_dir(d, phoneme_model=phoneme_model)
    if inventory_hash and info.get("inventory_hash") not in (None, inventory_hash):
        info.update(ok=False, code="invalid_head", reason="phone inventory mismatch")
    if "verdict" not in info or info["code"] in ("invalid_head", "model_mismatch"):
        info["ok"] = False
        return None, info
    try:
        head = load_head(d)
    except Exception as exc:  # noqa: BLE001
        info.update(ok=False, code="invalid_head", reason=f"cannot load weights: {type(exc).__name__}")
        return None, info
    head.info = {"version": info["version"], "dir": str(d), "verdict": info["verdict"], "metrics": info["metrics"]}
    if not info["ok"]:
        return None, info
    return head, info


def find_validated_head(
    root: str | Path | None,
    *,
    phoneme_model: str,
    inventory_hash: str | None = None,
) -> tuple[HeadModel | None, list[dict[str, Any]]]:
    """Newest valid head under ``root/<version>/`` (versions sort lexicographically)."""
    if root is None:
        return None, []
    r = Path(root)
    if not r.is_dir():
        return None, [{"dir": str(r), "ok": False, "reason": "no head directory"}]
    infos: list[dict[str, Any]] = []
    for d in sorted((p for p in r.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True):
        head, info = check_head_dir(d, phoneme_model=phoneme_model, inventory_hash=inventory_hash)
        infos.append(info)
        if head is not None:
            return head, infos
    return None, infos
