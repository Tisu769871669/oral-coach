"""GOPT-lite: training script on synthetic dumps, numpy/torch parity, loading gate, scorer integration."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import numpy as np
import pytest

from oral_coach.assess.features import FEATURE_VERSION, inventory_hash, phone_dim
from oral_coach.assess.head import check_head_dir, find_validated_head, load_head, sha256_file

REPO = Path(__file__).resolve().parent.parent
N_INV = 15  # small inventory for the synthetic data (len(PHONES) - 1 in test_assess_scorer)


def _load_trainer():
    spec = importlib.util.spec_from_file_location("train_assess_head", REPO / "tools" / "train_assess_head.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    import sys

    sys.modules["train_assess_head"] = mod  # dataclasses need the module registered
    spec.loader.exec_module(mod)
    return mod


def synthetic_dump(path: Path, n: int, seed: int) -> None:
    """Records shaped like bench_assess --dump: GOP features + aligned human labels."""
    rng = np.random.default_rng(seed)
    d = phone_dim(N_INV)
    lines = []
    for i in range(n):
        quality = rng.uniform(0.2, 1.0)
        n_words = int(rng.integers(2, 5))
        words, feats, pidx, widx = [], [], [], []
        for w in range(n_words):
            k = int(rng.integers(2, 5))
            labels = []
            for _ in range(k):
                good = rng.uniform() < quality
                row = rng.normal(0, 1, d)
                row[0] = 3.0 if good else -3.0  # first hyp_logpost slot carries the signal
                row[(N_INV + 1) + N_INV] = 0.9 if good else 0.1  # "posterior" scalar
                feats.append(np.round(row, 3).tolist())
                pidx.append(int(rng.integers(0, N_INV)))
                widx.append(w)
                labels.append(2.0 if good else 0.0)
            words.append({"human": round(10 * float(np.mean(labels)) / 2), "posteriors": [0.5] * k,
                          "phone_labels": labels, "pairs": []})
        lines.append(json.dumps({
            "n": i, "speaker": f"spk{i % 12}", "word_count_match": True, "words": words,
            "human": {"accuracy": round(10 * quality), "fluency": round(10 * quality), "prosodic": 7, "total": round(10 * quality)},
            "features": {"version": FEATURE_VERSION, "inventory_hash": inventory_hash([f"p{j}" for j in range(N_INV)]),
                         "n_inventory": N_INV, "phone_idx": pidx, "word_idx": widx, "phone_feats": feats,
                         "utt_feats": np.round(rng.normal(0, 1, 13), 3).tolist()},
        }))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def trained(tmp_path_factory):
    pytest.importorskip("torch")
    tmp = tmp_path_factory.mktemp("head")
    synthetic_dump(tmp / "train.jsonl", 120, 1)
    synthetic_dump(tmp / "test.jsonl", 40, 2)
    trainer = _load_trainer()
    out = tmp / "models_assess"
    rc = trainer.main(["--train", str(tmp / "train.jsonl"), "--test", str(tmp / "test.jsonl"),
                       "--phoneme-model", "fake/phoneme-ctc", "--out", str(out), "--epochs", "25", "--patience", "8",
                       "--json-out", str(tmp / "m.json")])
    assert rc == 0
    return tmp, out, json.loads((tmp / "m.json").read_text(encoding="utf-8"))


def test_trainer_outputs_reproducible_small_head(trained) -> None:
    tmp, out, m = trained
    d = Path(m["dir"])
    assert {p.name for p in d.iterdir()} == {"head.npz", "head.json", "metrics.json", "report.md"}
    assert d.parent == out and m["head_bytes"] < 5 * 1024 * 1024
    assert m["head_sha256"] == sha256_file(d / "head.npz")
    assert m["torch_numpy_max_abs_diff"] < 1e-4
    assert m["test"]["phone_pcc"] > 0.8 and m["test"]["word_accuracy_pcc"] > 0.5  # learnable synthetic signal
    assert m["verdict"]["pronunciation"] is False and m["verdict"]["enough_data"] is False  # only 40 test utts
    assert set(m["dev_scores"]) == {"mlp", "transformer"} and m["arch"] in m["dev_scores"]
    # same seed -> same weights
    trainer = _load_trainer()
    out2 = tmp / "again"
    trainer.main(["--train", str(tmp / "train.jsonl"), "--test", str(tmp / "test.jsonl"), "--phoneme-model",
                  "fake/phoneme-ctc", "--out", str(out2), "--epochs", "25", "--patience", "8", "--archs", m["arch"]])
    again = next(out2.iterdir())
    a, b = load_head(d), load_head(again)
    assert all(np.allclose(a.weights[k], b.weights[k]) for k in a.weights)


def test_loader_gate(trained, tmp_path: Path) -> None:
    _tmp, out, m = trained
    d = Path(m["dir"])
    head, info = check_head_dir(d, phoneme_model="fake/phoneme-ctc")
    assert head is None and "not validated on the full test split" in info["reason"]
    assert check_head_dir(d, phoneme_model="other/model")[1]["reason"].startswith("trained for")
    # a copy with passing full-test metrics but the wrong weight hash is refused
    good = tmp_path / "v2"
    good.mkdir()
    for name in ("head.npz", "head.json"):
        (good / name).write_bytes((d / name).read_bytes())
    metrics = json.loads((d / "metrics.json").read_text(encoding="utf-8"))
    metrics["test"].update(phone_pcc=0.5, word_accuracy_pcc=0.5, sentence_accuracy_pcc=0.7, sentence_fluency_pcc=0.6,
                           n_utterances=2500)
    metrics["head_sha256"] = "0" * 64
    (good / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
    assert check_head_dir(good, phoneme_model="fake/phoneme-ctc")[1]["reason"].startswith("metrics.json does not")
    metrics["head_sha256"] = sha256_file(good / "head.npz")
    (good / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
    head, info = check_head_dir(good, phoneme_model="fake/phoneme-ctc")
    assert head is not None and info["ok"] and info["verdict"]["fluency"] is True
    low = dict(metrics, test=dict(metrics["test"], word_accuracy_pcc=0.44))  # full split, one metric short
    (good / "metrics.json").write_text(json.dumps(low), encoding="utf-8")
    assert check_head_dir(good, phoneme_model="fake/phoneme-ctc")[1]["reason"] == "test metrics below the thresholds"
    (good / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
    found, infos = find_validated_head(tmp_path, phoneme_model="fake/phoneme-ctc")
    assert found is not None and found.info["dir"] == str(good)
    assert find_validated_head(tmp_path / "missing", phoneme_model="x")[0] is None


def test_scorer_uses_validated_head(trained, tmp_path: Path) -> None:
    from tests.test_assess_scorer import AUDIO, scorer

    _tmp, _out, m = trained
    head = load_head(Path(m["dir"]))
    head.info = {"version": "t", "verdict": {"pronunciation": True, "fluency": False}}
    probe = scorer("h ə l oʊ".split()).assess(AUDIO, reference_text="hello", mode="read_aloud", include_features=True)
    wrong = scorer("h ə l oʊ".split())
    wrong.head = head  # synthetic head: different phone inventory -> refused, GOP scores kept
    r0 = wrong.assess(AUDIO, reference_text="hello", mode="read_aloud")
    assert r0["validated"] is False and "head_inventory_mismatch" in r0["warnings"]
    head.config["inventory_hash"] = probe["features"]["inventory_hash"]
    sc = scorer("h ə l oʊ w ɜː l d".split())
    sc.head = head
    res = sc.assess(AUDIO, reference_text="hello world", mode="read_aloud")
    assert res["validated"] is True and res["validated_fluency"] is False and res["calibration"].startswith("head:")
    assert all(0 <= p["score"] <= 100 for w in res["words"] for p in w["phonemes"])
    assert res["scores"]["accuracy"] is not None and "head" in res["timing_ms"]
    plain = scorer("h ə l oʊ".split()).assess(AUDIO, reference_text="hello", mode="read_aloud", include_features=True)
    f = plain["features"]
    assert f["version"] == FEATURE_VERSION and len(f["phone_feats"]) == 4 and len(f["phone_feats"][0]) == phone_dim(f["n_inventory"])


def test_build_assessor_finds_head_and_fetches_from_drive(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from oral_coach.engine import bootstrap

    paths = SimpleNamespace(models_dir=tmp_path / "models", hf_cache_dir=tmp_path / "models" / "hf_cache")
    monkeypatch.delenv("ORAL_ASSESS_HEAD_DIR", raising=False)
    calls: list[list[str]] = []
    conf = tmp_path / "rclone.conf"
    conf.write_text("[gdrive]\ntype = drive\ntoken = {\"access_token\":\"SECRET\"}\n", encoding="utf-8")
    monkeypatch.setenv("ORAL_RCLONE_CONF", str(conf))
    monkeypatch.delenv("ORAL_ASSESS_HEAD_REMOTE", raising=False)
    monkeypatch.setattr(bootstrap.shutil, "which", lambda name: "/usr/bin/rclone" if name == "rclone" else None)
    assert bootstrap.fetch_heads_from_drive(tmp_path / "heads", run=lambda cmd: calls.append(cmd) or 0, log=lambda m: None)
    assert calls[0][:4] == ["rclone", "--config", str(conf), "copy"]
    assert calls[0][4] == "gdrive:oral-coach/models/assess" and "SECRET" not in " ".join(calls[0])
    monkeypatch.setenv("ORAL_ASSESS_HEAD_DIR", str(tmp_path / "none"))
    monkeypatch.setenv("ORAL_RCLONE_CONF", str(tmp_path / "no-such.conf"))  # never touch a real remote in tests
    logs: list[str] = []
    svc = bootstrap.build_assessor(paths, log=logs.append)
    assert svc is not None and any("no validated head" in line for line in logs)


def test_recommended_model(tmp_path: Path) -> None:
    from oral_coach.engine.bootstrap import recommended_model

    assert recommended_model(tmp_path) is None
    (tmp_path / "recommended.json").write_text('{"phoneme_model": "facebook/wav2vec2-xlsr-53-espeak-cv-ft"}', encoding="utf-8")
    assert recommended_model(tmp_path) == "facebook/wav2vec2-xlsr-53-espeak-cv-ft"
    (tmp_path / "recommended.json").write_text('{"phoneme_model": "evil/model"}', encoding="utf-8")
    assert recommended_model(tmp_path) is None


def test_colab_job_render_and_help() -> None:
    spec = importlib.util.spec_from_file_location("colab_assess_job", REPO / "tools" / "colab_assess_job.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    summary = {"started": "x", "minutes_total": 30, "recommended": {"phoneme_model": "m", "head": "h", "validated": False},
               "models": {"lv60": {"bench_test": {"correlation": {"sentence_accuracy_pcc": 0.6}}, "head_arch": "mlp",
                                   "head_test": {"phone_pcc": 0.5}, "head_verdict": {"pronunciation": False}}}}
    text = mod.render(summary)
    assert "| lv60 | 0.600 |" in text and "recommended" in text
    assert set(mod.MODELS) == {"lv60", "xlsr"}


@pytest.mark.parametrize("script", ["colab_assess_job.py", "engine_smoke.py", "train_assess_head.py"])
def test_tool_scripts_have_cli_help(script: str) -> None:
    import subprocess
    import sys

    r = subprocess.run([sys.executable, str(REPO / "tools" / script), "--help"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "usage" in r.stdout.lower()


def test_build_assessor_uses_the_head_pinned_by_the_auto_gate(trained, tmp_path: Path, monkeypatch) -> None:
    import shutil
    from types import SimpleNamespace

    from oral_coach.engine import bootstrap

    _tmp, _out, m = trained
    root = tmp_path / "models" / "assess"
    pinned = root / "20261201-000000-mlp-pinned"
    newer = root / "20261209-000000-mlp-newer"
    for d in (pinned, newer):
        shutil.copytree(Path(m["dir"]), d)
        metrics = json.loads((d / "metrics.json").read_text(encoding="utf-8"))
        metrics["test"].update(phone_pcc=0.5, word_accuracy_pcc=0.5, sentence_accuracy_pcc=0.7, sentence_fluency_pcc=0.6,
                               n_utterances=2500)
        (d / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
        cfg = json.loads((d / "head.json").read_text(encoding="utf-8"))
        (d / "head.json").write_text(json.dumps(dict(cfg, version=d.name)), encoding="utf-8")
    monkeypatch.delenv("ORAL_ASSESS_HEAD_DIR", raising=False)
    paths = SimpleNamespace(models_dir=tmp_path / "models", hf_cache_dir=tmp_path / "hf")
    logs: list[str] = []
    bootstrap.build_assessor(paths, model_id="fake/phoneme-ctc", head_version=pinned.name, log=logs.append)
    assert logs[-1].endswith(f"using validated GOPT-lite head {pinned.name}")  # not the newer one
    logs.clear()
    bootstrap.build_assessor(paths, model_id="fake/phoneme-ctc", log=logs.append)  # ORAL_ASSESS=1: newest passing
    assert logs[-1].endswith(f"using validated GOPT-lite head {newer.name}")
