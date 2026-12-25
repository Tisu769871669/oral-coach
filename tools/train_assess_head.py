#!/usr/bin/env python3
"""Train the GOPT-lite scoring head on speechocean762 GOP features (from ``bench_assess.py --dump``).

Inputs are the per-phone GOP feature vectors (:mod:`oral_coach.assess.features`) of every
utterance; targets are the expert scores: phone accuracy (0-2), word accuracy (0-10),
utterance accuracy / fluency / prosody / total (0-10). One small network predicts all of
them (multi-task). Two architectures are trained and the better one on a speaker-disjoint
dev split of *train* is kept:

* ``mlp``          -- per-phone MLP + mean pooling (fastest);
* ``transformer``  -- GOPT-style 2-layer pre-LN Transformer over the phone sequence.

The selected model is evaluated once on the *test* dump with the numpy inference code the
engine uses (:class:`oral_coach.assess.head.HeadModel`), so the reported metrics are exactly
what the engine will produce. Output (``--out <dir>``)::

    <dir>/<version>/head.npz  head.json  metrics.json  report.md

``metrics.json`` holds the test correlations, the validation verdict (thresholds in
``oral_coach/assess/validation.py``) and the sha256 of ``head.npz``; the engine only uses a
head whose recorded metrics pass. Seeds are fixed (``--seed``) and training runs on CPU, so
results are reproducible.

Example::

    python tools/train_assess_head.py --train eval/features/train.npz --test eval/features/test.npz \\
        --phoneme-model facebook/wav2vec2-lv-60-espeak-cv-ft --out out/heads
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oral_coach.assess.dumps import read_records  # noqa: E402
from oral_coach.assess.features import FEATURE_VERSION  # noqa: E402
from oral_coach.assess.head import UTT_TARGETS, HeadModel, sha256_file  # noqa: E402
from oral_coach.assess.validation import verdict  # noqa: E402

ARCHS: dict[str, dict[str, Any]] = {
    "mlp": {"arch": "mlp", "d": 64, "emb": 16, "lr": 2e-3},
    "transformer": {"arch": "transformer", "d": 48, "emb": 16, "layers": 2, "heads": 4, "ff": 96, "max_len": 128, "lr": 1e-3},
}


# ----------------------------------------------------------------------------- data


@dataclass
class Utt:
    phone_feats: np.ndarray  # (N, D)
    phone_idx: np.ndarray  # (N,)
    word_idx: np.ndarray  # (N,)
    utt_feats: np.ndarray  # (U,)
    phone_y: np.ndarray  # (N,) 0..1 or nan
    word_y: np.ndarray  # (W,) 0..1, word order = sorted unique word_idx
    utt_y: np.ndarray  # (4,) 0..1 or nan
    speaker: str
    meta: dict[str, Any]


def load_dump(path: str | Path) -> tuple[list[Utt], dict[str, Any]]:
    utts: list[Utt] = []
    info: dict[str, Any] = {"records": 0, "skipped": 0, "inventory_hash": None, "n_inventory": None}
    for rec in read_records(path):
        info["records"] += 1
        f = rec.get("features")
        words = rec.get("words") or []
        if not f or not rec.get("word_count_match") or not words or f.get("version") != FEATURE_VERSION:
            info["skipped"] += 1
            continue
        info["inventory_hash"] = info["inventory_hash"] or f["inventory_hash"]
        info["n_inventory"] = info["n_inventory"] or f["n_inventory"]
        pf = np.asarray(f["phone_feats"], dtype=np.float32)
        labels: list[float | None] = []
        for w in words:
            labels.extend(w.get("phone_labels") or [None] * len(w.get("posteriors") or []))
        if len(labels) != pf.shape[0]:
            info["skipped"] += 1
            continue
        wid = np.asarray(f["word_idx"], dtype=np.int64)
        uniq = sorted(set(wid.tolist()))
        if len(uniq) != len(words):
            info["skipped"] += 1
            continue
        h = rec.get("human") or {}
        utts.append(Utt(
            phone_feats=pf,
            phone_idx=np.asarray(f["phone_idx"], dtype=np.int64),
            word_idx=np.asarray([uniq.index(w) for w in wid], dtype=np.int64),
            utt_feats=np.asarray(f["utt_feats"], dtype=np.float32),
            phone_y=np.asarray([np.nan if v is None else v / 2.0 for v in labels], dtype=np.float32),
            word_y=np.asarray([float(w["human"]) / 10.0 for w in words], dtype=np.float32),
            utt_y=np.asarray([np.nan if h.get(k) is None else float(h[k]) / 10.0 for k in UTT_TARGETS], dtype=np.float32),
            speaker=str(rec.get("speaker") or rec.get("n")),
            meta={"n": rec.get("n")},
        ))
    return utts, info


def speaker_split(utts: list[Utt], dev_frac: float, seed: int) -> tuple[list[Utt], list[Utt]]:
    speakers = sorted({u.speaker for u in utts})
    rng = random.Random(seed)
    rng.shuffle(speakers)
    n_dev = max(1, int(round(len(speakers) * dev_frac)))
    dev = set(speakers[:n_dev])
    return [u for u in utts if u.speaker not in dev], [u for u in utts if u.speaker in dev]


# ----------------------------------------------------------------------------- stats


def pearson(x: list[float], y: list[float]) -> float | None:
    a = np.asarray(x, dtype=np.float64)
    b = np.asarray(y, dtype=np.float64)
    if a.size < 3 or a.std() == 0 or b.std() == 0:
        return None
    return float(np.corrcoef(a, b)[0, 1])


def evaluate_numpy(head: HeadModel, utts: list[Utt]) -> dict[str, Any]:
    """Correlations using the engine's numpy inference (the shipped code path)."""
    ph_p, ph_y, w_p, w_y = [], [], [], []
    ut = {k: ([], []) for k in UTT_TARGETS}
    t0 = time.perf_counter()
    for u in utts:
        pred = head.predict({"phone_feats": u.phone_feats, "phone_idx": u.phone_idx, "word_idx": u.word_idx,
                             "utt_feats": u.utt_feats})
        for p, y in zip(pred["phone"], u.phone_y):
            if not np.isnan(y):
                ph_p.append(p)
                ph_y.append(float(y) * 2)
        for wi, y in enumerate(u.word_y):
            w_p.append(pred["word"][wi])
            w_y.append(float(y) * 10)
        for i, k in enumerate(UTT_TARGETS):
            if not np.isnan(u.utt_y[i]):
                ut[k][0].append(pred["utt"][k])
                ut[k][1].append(float(u.utt_y[i]) * 10)
    ms = 1000 * (time.perf_counter() - t0) / max(1, len(utts))
    return {
        "phone_pcc": pearson(ph_p, ph_y),
        "word_accuracy_pcc": pearson(w_p, w_y),
        "sentence_accuracy_pcc": pearson(*ut["accuracy"]),
        "sentence_fluency_pcc": pearson(*ut["fluency"]),
        "sentence_prosodic_pcc": pearson(*ut["prosodic"]),
        "sentence_total_pcc": pearson(*ut["total"]),
        "n_phones": len(ph_y), "n_words": len(w_y), "n_utterances": len(utts),
        "cpu_ms_per_utterance": round(ms, 3),
    }


def dev_score(m: dict[str, Any]) -> float:
    keys = ("phone_pcc", "word_accuracy_pcc", "sentence_accuracy_pcc", "sentence_fluency_pcc")
    return float(np.mean([m[k] if m.get(k) is not None else 0.0 for k in keys]))


# ----------------------------------------------------------------------------- torch model


def build_torch_model(cfg: dict[str, Any], d_in: int, n_inv: int, n_utt: int):
    import torch
    from torch import nn

    class Layer(nn.Module):
        def __init__(self, d: int, ff: int) -> None:
            super().__init__()
            self.ln1 = nn.LayerNorm(d)
            self.qkv = nn.Linear(d, 3 * d)
            self.proj = nn.Linear(d, d)
            self.ln2 = nn.LayerNorm(d)
            self.ff1 = nn.Linear(d, ff)
            self.ff2 = nn.Linear(ff, d)

    class Head(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            d = cfg["d"]
            self.cfg = cfg
            self.emb = nn.Embedding(n_inv + 1, cfg["emb"])
            self.inp = nn.Linear(d_in + cfg["emb"], d)
            if cfg["arch"] == "mlp":
                self.mlp = nn.Linear(d, d)
            else:
                self.pos = nn.Embedding(cfg["max_len"], d)
                self.layers = nn.ModuleList([Layer(d, cfg["ff"]) for _ in range(cfg["layers"])])
                self.ln_f = nn.LayerNorm(d)
            self.phone_head = nn.Linear(d, 1)
            self.word_head1 = nn.Linear(d, d)
            self.word_head2 = nn.Linear(d, 1)
            self.utt_head1 = nn.Linear(d + n_utt, d)
            self.utt_head2 = nn.Linear(d, len(UTT_TARGETS))

        def encode(self, x, idx, mask):  # x (B,N,D) idx (B,N) mask (B,N) bool
            h = self.inp(torch.cat([x, self.emb(idx)], dim=-1))
            if self.cfg["arch"] == "mlp":
                return torch.relu(self.mlp(torch.relu(h)))
            n = h.shape[1]
            pos = torch.clamp(torch.arange(n), max=self.pos.num_embeddings - 1)
            h = h + self.pos(pos)[None]
            heads = self.cfg["heads"]
            b, _, d = h.shape
            hd = d // heads
            key_mask = (~mask)[:, None, None, :]
            for layer in self.layers:
                a = layer.ln1(h)
                q, k, v = layer.qkv(a).split(d, dim=-1)
                q = q.view(b, n, heads, hd).transpose(1, 2)
                k = k.view(b, n, heads, hd).transpose(1, 2)
                v = v.view(b, n, heads, hd).transpose(1, 2)
                att = (q @ k.transpose(-1, -2)) / math.sqrt(hd)
                att = att.masked_fill(key_mask, -1e9).softmax(dim=-1)
                out = (att @ v).transpose(1, 2).reshape(b, n, d)
                h = h + layer.proj(out)
                f = layer.ln2(h)
                h = h + layer.ff2(torch.relu(layer.ff1(f)))
            return self.ln_f(h)

        def forward(self, x, idx, mask, words, u):  # words (B,W,N) row-normalised
            h = self.encode(x, idx, mask)
            phone = torch.sigmoid(self.phone_head(h))[..., 0]
            wv = words @ h
            word = torch.sigmoid(self.word_head2(torch.relu(self.word_head1(wv))))[..., 0]
            m = mask.float()[..., None]
            pooled = (h * m).sum(1) / m.sum(1).clamp(min=1)
            utt = torch.sigmoid(self.utt_head2(torch.relu(self.utt_head1(torch.cat([pooled, u], dim=-1)))))
            return phone, word, utt

    return Head()


def batches(utts: list[Utt], bs: int, rng: random.Random, norm: dict[str, np.ndarray], shuffle: bool):
    import torch

    order = list(range(len(utts)))
    if shuffle:
        rng.shuffle(order)
    for s in range(0, len(order), bs):
        chunk = [utts[i] for i in order[s : s + bs]]
        B = len(chunk)
        N = max(u.phone_feats.shape[0] for u in chunk)
        W = max(len(u.word_y) for u in chunk)
        D = chunk[0].phone_feats.shape[1]
        x = np.zeros((B, N, D), np.float32)
        idx = np.zeros((B, N), np.int64)
        mask = np.zeros((B, N), bool)
        words = np.zeros((B, W, N), np.float32)
        py = np.full((B, N), np.nan, np.float32)
        wy = np.full((B, W), np.nan, np.float32)
        uy = np.full((B, len(UTT_TARGETS)), np.nan, np.float32)
        uf = np.zeros((B, chunk[0].utt_feats.shape[0]), np.float32)
        for b, u in enumerate(chunk):
            n = u.phone_feats.shape[0]
            x[b, :n] = (u.phone_feats - norm["phone_mean"]) / norm["phone_std"]
            idx[b, :n] = u.phone_idx
            mask[b, :n] = True
            for k, w in enumerate(u.word_idx):
                words[b, w, k] = 1.0
            words[b] /= np.maximum(words[b].sum(axis=1, keepdims=True), 1.0)
            py[b, :n] = u.phone_y
            wy[b, : len(u.word_y)] = u.word_y
            uy[b] = u.utt_y
            uf[b] = (u.utt_feats - norm["utt_mean"]) / norm["utt_std"]
        yield tuple(torch.from_numpy(a) for a in (x, idx, mask, words, uf, py, wy, uy))


def masked_mse(pred, target):
    import torch

    m = ~torch.isnan(target)
    if m.sum() == 0:
        return pred.sum() * 0.0
    return ((pred[m] - target[m]) ** 2).mean()


def export_numpy(model: Any, cfg: dict[str, Any], norm: dict[str, np.ndarray], meta: dict[str, Any]) -> HeadModel:
    weights = {k: v.detach().cpu().numpy().astype(np.float32) for k, v in model.state_dict().items()}
    for k, v in norm.items():
        weights[f"norm.{k}"] = v.astype(np.float32)
    config = {**{k: v for k, v in cfg.items() if k != "lr"}, **meta}
    return HeadModel(config=config, weights={k: v.astype(np.float64) for k, v in weights.items()})


def train_one(arch: str, train: list[Utt], dev: list[Utt], norm: dict[str, np.ndarray], meta: dict[str, Any], *,
              seed: int, epochs: int, patience: int, batch_size: int, log=print) -> tuple[HeadModel, dict[str, Any], Any]:
    import torch

    cfg = dict(ARCHS[arch])
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.use_deterministic_algorithms(True)
    model = build_torch_model(cfg, train[0].phone_feats.shape[1], int(meta["n_inventory"]), train[0].utt_feats.shape[0])
    opt = torch.optim.AdamW(model.parameters(), lr=cfg["lr"], weight_decay=1e-4)
    rng = random.Random(seed)
    best: tuple[float, dict[str, Any], dict[str, Any]] | None = None
    bad = 0
    for ep in range(epochs):
        model.train()
        for x, idx, mask, words, uf, py, wy, uy in batches(train, batch_size, rng, norm, shuffle=True):
            p, w, u = model(x, idx, mask, words, uf)
            loss = masked_mse(p, py) + masked_mse(w, wy) + masked_mse(u, uy)
            opt.zero_grad()
            loss.backward()
            opt.step()
        model.eval()
        with torch.no_grad():
            head = export_numpy(model, cfg, norm, meta)
        m = evaluate_numpy(head, dev)
        score = dev_score(m)
        if best is None or score > best[0] + 1e-4:
            best = (score, {k: v.clone() for k, v in model.state_dict().items()}, m)
            bad = 0
        else:
            bad += 1
        if (ep + 1) % 10 == 0:
            log(f"  [{arch}] epoch {ep + 1}: dev score {score:.4f} (best {best[0]:.4f})")
        if bad >= patience:
            break
    assert best is not None
    model.load_state_dict(best[1])
    model.eval()
    return export_numpy(model, cfg, norm, meta), best[2], model


def torch_numpy_parity(model: Any, head: HeadModel, utt: Utt, norm: dict[str, np.ndarray]) -> float:
    import torch

    with torch.no_grad():
        x, idx, mask, words, uf, *_ = next(batches([utt], 1, random.Random(0), norm, shuffle=False))
        p, _w, u = model(x, idx, mask, words, uf)
    pred = head.predict({"phone_feats": utt.phone_feats, "phone_idx": utt.phone_idx, "word_idx": utt.word_idx,
                         "utt_feats": utt.utt_feats})
    return float(max(np.abs(np.asarray(pred["phone"]) / 100 - p[0].numpy()).max(),
                     np.abs(np.asarray([pred["utt"][k] for k in UTT_TARGETS]) / 100 - u[0].numpy()).max()))


# ----------------------------------------------------------------------------- main


def save_head(head: HeadModel, out_root: Path, metrics: dict[str, Any]) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    tmp = out_root / f".tmp-{stamp}"
    tmp.mkdir(parents=True, exist_ok=True)
    npz = tmp / "head.npz"
    np.savez(npz, **{k: v.astype(np.float32) for k, v in head.weights.items()})
    digest = sha256_file(npz)
    version = f"{stamp}-{head.config['arch']}-{Path(head.config['phoneme_model']).name.split('-espeak')[0]}-{digest[:8]}"
    head.config["version"] = version
    (tmp / "head.json").write_text(json.dumps(head.config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    metrics = dict(metrics, version=version, head_sha256=digest, head_bytes=npz.stat().st_size)
    (tmp / "metrics.json").write_text(json.dumps(metrics, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (tmp / "report.md").write_text(render_report(metrics), encoding="utf-8")
    final = out_root / version
    tmp.rename(final)
    return final


def render_report(m: dict[str, Any]) -> str:
    t = m["test"]
    v = m["verdict"]

    def f(x: Any) -> str:
        return f"{x:.3f}" if isinstance(x, float) else str(x)

    lines = [
        f"# GOPT-lite head {m.get('version', '')}", "",
        f"- phoneme model: `{m['phoneme_model']}`; arch: `{m['arch']}` (selected on dev: "
        + ", ".join(f"{k} {f(s)}" for k, s in m["dev_scores"].items()) + ")",
        f"- train utterances {m['n_train']}, dev {m['n_dev']}, test {t['n_utterances']}; seed {m['seed']}; "
        f"weights {m.get('head_bytes', 0) / 1024:.0f} KB; numpy inference {f(t['cpu_ms_per_utterance'])} ms/utt",
        "", "| metric (test) | PCC | threshold |", "| :-- | :-- | :-- |",
    ]
    th = v["thresholds"]
    for k in ("phone_pcc", "word_accuracy_pcc", "sentence_accuracy_pcc", "sentence_fluency_pcc", "sentence_prosodic_pcc",
              "sentence_total_pcc"):
        lines.append(f"| {k} | {f(t.get(k))} | {th.get(k, '')} |")
    lines += ["", f"- verdict: pronunciation **{v['pronunciation']}**, fluency **{v['fluency']}** "
                  f"(needs the full test split, ≥ {th['min_utterances']} utterances; here {v['n_utterances']})", ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--train", required=True, help="bench_assess --dump of the train split")
    ap.add_argument("--test", required=True, help="bench_assess --dump of the test split")
    ap.add_argument("--phoneme-model", required=True)
    ap.add_argument("--out", required=True, help="models/assess root; a <version>/ dir is created")
    ap.add_argument("--archs", nargs="+", default=list(ARCHS), choices=list(ARCHS))
    ap.add_argument("--seed", type=int, default=762)
    ap.add_argument("--epochs", type=int, default=120)
    ap.add_argument("--patience", type=int, default=15)
    ap.add_argument("--batch-size", type=int, default=32)
    ap.add_argument("--dev-frac", type=float, default=0.12)
    ap.add_argument("--json-out", default=None)
    args = ap.parse_args(argv)

    import torch

    torch.set_num_threads(min(4, torch.get_num_threads()))
    train_all, tinfo = load_dump(args.train)
    test, sinfo = load_dump(args.test)
    if not train_all or not test:
        print("no usable records (dumps need features; run bench_assess.py with --dump)", file=sys.stderr)
        return 2
    if tinfo["inventory_hash"] != sinfo["inventory_hash"]:
        print("train / test dumps come from different phone inventories", file=sys.stderr)
        return 2
    train, dev = speaker_split(train_all, args.dev_frac, args.seed)
    pf = np.concatenate([u.phone_feats for u in train])
    uf = np.stack([u.utt_feats for u in train])
    norm = {"phone_mean": pf.mean(0), "phone_std": np.maximum(pf.std(0), 1e-3),
            "utt_mean": uf.mean(0), "utt_std": np.maximum(uf.std(0), 1e-3)}
    meta = {"feature_version": FEATURE_VERSION, "inventory_hash": tinfo["inventory_hash"],
            "n_inventory": tinfo["n_inventory"], "phoneme_model": args.phoneme_model, "utt_targets": list(UTT_TARGETS)}
    results = {}
    for arch in args.archs:
        print(f"training {arch} on {len(train)} utterances (dev {len(dev)})", file=sys.stderr)
        head, dev_metrics, model = train_one(arch, train, dev, norm, meta, seed=args.seed, epochs=args.epochs,
                                             patience=args.patience, batch_size=args.batch_size,
                                             log=lambda m: print(m, file=sys.stderr))
        parity = torch_numpy_parity(model, head, dev[0], norm)
        results[arch] = (dev_score(dev_metrics), head, dev_metrics, parity)
    best_arch = max(results, key=lambda a: results[a][0])
    _score, head, dev_metrics, parity = results[best_arch]
    test_metrics = evaluate_numpy(head, test)
    metrics = {
        "phoneme_model": args.phoneme_model, "arch": best_arch, "seed": args.seed, "feature_version": FEATURE_VERSION,
        "n_train": len(train), "n_dev": len(dev), "dev": dev_metrics,
        "dev_scores": {a: round(r[0], 4) for a, r in results.items()},
        "torch_numpy_max_abs_diff": parity,
        "test_split": "test", "test": test_metrics,
        "verdict": verdict(test_metrics, "test", test_metrics["n_utterances"]),
        "dumps": {"train": str(args.train), "test": str(args.test), "train_info": tinfo, "test_info": sinfo},
    }
    out_dir = save_head(head, Path(args.out), metrics)
    metrics = json.loads((out_dir / "metrics.json").read_text(encoding="utf-8"))
    print(json.dumps({"dir": str(out_dir), "arch": best_arch, "test": test_metrics, "verdict": metrics["verdict"]},
                     indent=2, ensure_ascii=False))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(dict(metrics, dir=str(out_dir)), indent=2, ensure_ascii=False) + "\n",
                                       encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
