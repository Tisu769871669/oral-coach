"""The published numbers, the shipped features and the demo's recorded results must agree."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import numpy as np
import pytest

from oral_coach.assess.dumps import read_records, write_npz
from oral_coach.assess.gate import inspect_head_dir
from oral_coach.assess.versions import SHIPPED_HEAD
from tests.test_assess_head import synthetic_dump

REPO = Path(__file__).resolve().parent.parent
HEAD = REPO / "eval" / "heads" / SHIPPED_HEAD
PUBLISHED = {"v1": ("0.602", "0.411", "0.456", "0.432"), "v2": ("0.790", "0.656", "0.666", "0.814")}


def _tool(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_t", REPO / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_npz_dump_is_lossless(tmp_path: Path) -> None:
    src = tmp_path / "d.jsonl"
    synthetic_dump(src, 20, seed=3)
    recs = read_records(src)
    for r in recs:  # fields the synthetic dumps leave out
        r.update(text="a b", audio_seconds=1.5, fluency_score=None, completeness=100)
        r["human"]["completeness"] = 10.0
    write_npz(recs, tmp_path / "d.npz")
    back = read_records(tmp_path / "d.npz")
    assert len(back) == len(recs)
    for a, b in zip(recs, back):
        np.testing.assert_allclose(np.asarray(a["features"]["phone_feats"]), b["features"]["phone_feats"], atol=1e-9)
        for k in ("phone_idx", "word_idx", "utt_feats"):
            assert a["features"][k] == b["features"][k]
        assert [(w["human"], w["phone_labels"]) for w in a["words"]] == [(w["human"], w["phone_labels"]) for w in b["words"]]
        assert a["human"] == b["human"] and a["speaker"] == b["speaker"] and b["fluency_score"] is None


def test_evaluate_reproduces_the_published_table(capsys: pytest.CaptureFixture[str]) -> None:
    assert _tool("evaluate").main([]) == 0
    out = capsys.readouterr().out
    for version, numbers in PUBLISHED.items():
        line = next(x for x in out.splitlines() if x.startswith(version))
        assert tuple(re.findall(r"0\.\d{3}", line)) == numbers
    for doc in ("README.md", "README.en.md", "docs/evaluation.md"):
        text = (REPO / doc).read_text(encoding="utf-8")
        for numbers in PUBLISHED.values():
            assert re.search(r"\D+".join(re.escape(n) for n in numbers), text), (doc, numbers)


def test_shipped_head_passes_the_engine_gate() -> None:
    info = inspect_head_dir(HEAD, phoneme_model="facebook/wav2vec2-lv-60-espeak-cv-ft")
    assert info["ok"], info


def test_demo_results_come_from_the_shipped_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _tool("build_demo")
    shipped = json.loads((REPO / "demo" / "data" / "clips.json").read_text(encoding="utf-8"))
    by_n = {r["n"]: r for r in read_records(REPO / "eval" / "features" / "test.npz")}
    head = mod.load_head(HEAD)
    for c in shipped["clips"]:
        assert mod.clip(by_n[c["row"]], c["text"], head) == c
        assert c["age"] >= 18  # half of the dataset are children; the demo only uses adults


def test_engine_falls_back_to_the_shipped_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from oral_coach.assess.gate import decide
    from oral_coach.engine.bootstrap import head_root

    monkeypatch.delenv("ORAL_ASSESS_HEAD_DIR", raising=False)
    root = head_root(SimpleNamespace(models_dir=tmp_path))
    d = decide("auto", head_root=root, vram_gb=22.5, duplex=False)
    assert d.enabled and d.reason == "validated_head" and d.head_version == SHIPPED_HEAD
    stored = tmp_path / "assess" / "20270101-other"
    stored.mkdir(parents=True)
    (stored / "head.npz").write_bytes(b"x")
    assert head_root(SimpleNamespace(models_dir=tmp_path)) == tmp_path / "assess"  # the user's own heads win
