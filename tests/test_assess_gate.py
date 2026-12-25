"""ORAL_ASSESS=auto|1|0 decision (oral_coach.assess.gate) and how the engine reports it."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from oral_coach.assess.gate import (
    DECISION_ENV,
    AssessDecision,
    decide,
    fetch_small_files,
    inspect_head_dir,
    needed_vram_gb,
    parse_mode,
)
from oral_coach.assess.versions import DEFAULT_PHONEME_MODEL, FEATURE_VERSION

REPO = Path(__file__).resolve().parent.parent
XLSR = "facebook/wav2vec2-xlsr-53-espeak-cv-ft"
PASS = {"phone_pcc": 0.5, "word_accuracy_pcc": 0.5, "sentence_accuracy_pcc": 0.7, "sentence_fluency_pcc": 0.6,
        "n_utterances": 2500}
L4 = 22.5


def make_head(root: Path, version: str, *, model: str = DEFAULT_PHONEME_MODEL, test: dict | None = None,
              split: str = "test", feature_version: str = FEATURE_VERSION, good_hash: bool = True) -> Path:
    d = root / version
    d.mkdir(parents=True)
    (d / "head.npz").write_bytes(b"weights-" + version.encode())
    digest = hashlib.sha256((d / "head.npz").read_bytes()).hexdigest()
    (d / "head.json").write_text(json.dumps({"version": version, "phoneme_model": model, "feature_version": feature_version,
                                             "inventory_hash": "inv"}), encoding="utf-8")
    (d / "metrics.json").write_text(json.dumps({"test_split": split, "test": dict(PASS if test is None else test),
                                                "head_sha256": digest if good_hash else "0" * 64}), encoding="utf-8")
    return d


def auto(root: Path, **kw):
    kw.setdefault("vram_gb", L4)
    kw.setdefault("duplex", False)
    return decide(kw.pop("mode", "auto"), head_root=root, **kw)


def test_parse_mode() -> None:
    assert [parse_mode(v) for v in (None, "", "auto", "AUTO", "1", "true", "on", "0", "false", "off", "no")] == \
        ["auto", "auto", "auto", "auto", "on", "on", "on", "off", "off", "off", "off"]


def test_forced_modes_skip_the_checks(tmp_path: Path) -> None:
    off = decide("0", head_root=tmp_path, vram_gb=L4, duplex=False, fetch=lambda r: pytest.fail("no fetch"))
    on = decide("1", head_root=tmp_path, vram_gb=0, duplex=True, fetch=lambda r: pytest.fail("no fetch"))
    assert (off.enabled, off.reason) == (False, "forced_off")
    assert (on.enabled, on.reason) == (True, "forced_on")


def test_auto_enables_only_a_fully_validated_head(tmp_path: Path) -> None:
    make_head(tmp_path, "20261201-000000-mlp-old")
    d = auto(tmp_path)
    assert d.enabled and d.reason == "validated_head" and d.head_version == "20261201-000000-mlp-old"
    assert d.phoneme_model == DEFAULT_PHONEME_MODEL and d.public()["validated"] is True


@pytest.mark.parametrize("kwargs, reason", [
    ({"test": dict(PASS, n_utterances=200)}, "not_full_test"),
    ({"split": "train"}, "not_full_test"),
    ({"test": dict(PASS, word_accuracy_pcc=0.44)}, "below_threshold"),
    ({"test": dict(PASS, sentence_fluency_pcc=0.5)}, "below_threshold"),  # auto needs all four
    ({"model": XLSR}, "model_mismatch"),
    ({"good_hash": False}, "invalid_head"),
    ({"feature_version": "gopt-lite-f0"}, "invalid_head"),
])
def test_auto_refuses(tmp_path: Path, kwargs: dict, reason: str) -> None:
    make_head(tmp_path, "20261201-000000-mlp", **kwargs)
    d = auto(tmp_path)
    assert not d.enabled and d.reason == reason, d
    assert d.public()["validated"] is False and d.message


def test_auto_picks_newest_passing_head_and_recommended_model(tmp_path: Path) -> None:
    make_head(tmp_path, "20261203-000000-mlp-xlsr-bad", model=XLSR, test=dict(PASS, n_utterances=100))
    make_head(tmp_path, "20261202-000000-mlp-xlsr-good", model=XLSR)
    make_head(tmp_path, "20261204-000000-mlp-lv60", model=DEFAULT_PHONEME_MODEL)
    (tmp_path / "recommended.json").write_text(json.dumps({"phoneme_model": XLSR}), encoding="utf-8")
    d = auto(tmp_path)
    assert d.enabled and d.phoneme_model == XLSR and d.head_version == "20261202-000000-mlp-xlsr-good"
    over = auto(tmp_path, model_override=DEFAULT_PHONEME_MODEL)  # ORAL_ASSESS_MODEL wins over recommended.json
    assert over.enabled and over.head_version == "20261204-000000-mlp-lv60"


def test_auto_reports_the_relevant_problem(tmp_path: Path) -> None:
    make_head(tmp_path, "20261203-000000-mlp-xlsr", model=XLSR)
    make_head(tmp_path, "20261202-000000-mlp-lv60", test=dict(PASS, n_utterances=300))
    d = auto(tmp_path)
    assert d.reason == "not_full_test" and d.head_version == "20261202-000000-mlp-lv60"


def test_auto_vram_rules(tmp_path: Path) -> None:
    make_head(tmp_path, "20261201-000000-mlp")
    assert needed_vram_gb(False) == 15.3 and needed_vram_gb(True) == 17.9
    assert auto(tmp_path, vram_gb=0).reason == "no_gpu"
    t4 = auto(tmp_path, vram_gb=15.0)
    assert t4.reason == "vram" and "Coach" in t4.detail
    assert auto(tmp_path, vram_gb=16.0).enabled  # Coach only
    duplex16 = auto(tmp_path, vram_gb=16.0, duplex=True)
    assert duplex16.reason == "vram" and "Duplex" in duplex16.detail
    assert auto(tmp_path, vram_gb=L4, duplex=True).enabled  # L4 + Moshi bf16


def test_auto_fetches_small_files_only_when_missing(tmp_path: Path) -> None:
    calls: list[Path] = []

    def fetch(root: Path) -> bool:
        calls.append(root)
        make_head(root, "20261201-000000-mlp")
        return True

    root = tmp_path / "heads"
    assert auto(root, fetch=fetch).enabled and calls == [root]
    assert auto(root, fetch=fetch).enabled and calls == [root]  # already local: no second fetch
    empty = auto(tmp_path / "none", fetch=lambda r: False)
    assert empty.reason == "no_heads" and not empty.enabled


def test_fetch_small_files_command(tmp_path: Path, monkeypatch) -> None:
    import shutil

    conf = tmp_path / "rclone.conf"
    conf.write_text("[gdrive]\ntype = drive\ntoken = {\"refresh_token\":\"SECRET-TOKEN\"}\n", encoding="utf-8")
    monkeypatch.setenv("ORAL_RCLONE_CONF", str(conf))
    monkeypatch.delenv("ORAL_ASSESS_HEAD_REMOTE", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/rclone")
    calls: list[list[str]] = []
    logs: list[str] = []
    assert fetch_small_files(tmp_path / "h", run=lambda cmd: calls.append(cmd) or 0, log=logs.append)
    cmd = calls[0]
    assert cmd[:5] == ["rclone", "--config", str(conf), "copy", "gdrive:oral-coach/models/assess"]
    assert "SECRET" not in " ".join(cmd + logs)
    includes = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--include"]
    assert includes == ["recommended.json", "*/head.json", "*/metrics.json", "*/head.npz"]
    assert "--max-size" in cmd  # never the phoneme model or the dumps
    monkeypatch.setenv("ORAL_RCLONE_CONF", str(tmp_path / "missing.conf"))
    assert fetch_small_files(tmp_path / "h", run=lambda cmd: pytest.fail("no rclone"), log=lambda m: None) is False


def test_decision_json_roundtrip_and_summary() -> None:
    d = AssessDecision(True, "auto", "validated_head", phoneme_model=XLSR, head_version="v1", vram_gb=22.5, needed_gb=15.3)
    assert AssessDecision.from_json(d.to_json()) == d
    assert AssessDecision.from_json("not json") is None and AssessDecision.from_json(None) is None
    assert "开" in d.summary_zh() and "v1" in d.summary_zh()
    off = AssessDecision(False, "auto", "not_full_test")
    assert "只算流利度" in off.summary_zh() and "部分 test" in off.summary_zh()


def test_inspect_head_dir_subset_reason(tmp_path: Path) -> None:
    d = make_head(tmp_path, "v", test=dict(PASS, n_utterances=10))
    info = inspect_head_dir(d, phoneme_model=DEFAULT_PHONEME_MODEL)
    assert info["code"] == "not_full_test" and not info["ok"] and "(10 < 2000 utterances)" in info["reason"]


def test_gate_and_engine_config_are_stdlib_only() -> None:
    code = ("import sys; import oral_coach.engine.config, oral_coach.assess.gate, oral_coach.engine.bootstrap; "
            "print(sorted(m for m in ('numpy', 'torch', 'transformers') if m in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and out.stdout.strip() == "[]", out.stderr


def test_resolve_assess_caches_the_decision_for_the_serve_stage(tmp_path: Path, monkeypatch) -> None:
    import os

    from oral_coach.engine import bootstrap

    make_head(tmp_path / "models" / "assess", "20261201-000000-mlp")
    monkeypatch.delenv("ORAL_ASSESS_HEAD_DIR", raising=False)
    paths = SimpleNamespace(models_dir=tmp_path / "models")
    l4 = SimpleNamespace(gpu=SimpleNamespace(vram_gb=22.5, tier=SimpleNamespace(value="L4")),
                         duplex=SimpleNamespace(enabled=False))
    logs: list[str] = []
    d = bootstrap.resolve_assess("auto", paths, l4, log=logs.append)
    assert d.enabled and json.loads(os.environ[DECISION_ENV])["head_version"] == "20261201-000000-mlp"
    assert any("发音评测：开" in line for line in logs)
    cpu = SimpleNamespace(gpu=SimpleNamespace(vram_gb=0.0, tier=SimpleNamespace(value="CPU")), duplex=l4.duplex)
    assert bootstrap.resolve_assess("auto", paths, cpu) == d  # serve stage reuses the bootstrap decision
    os.environ.pop(DECISION_ENV)
    assert bootstrap.resolve_assess("auto", paths, cpu).reason == "no_gpu"


def _conf(tmp_path: Path, text: str, name: str = "rclone.conf") -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_remote_names_only_read_section_headers(tmp_path: Path) -> None:
    from oral_coach.assess.gate import rclone_remote_names

    conf = _conf(tmp_path, "# comment [not]\n[gdrive]\ntype = drive\n"
                           'token = {"access_token":"ya29.SECRET","expiry":"[2026]"}\nscope = drive\n')
    assert rclone_remote_names(conf) == ["gdrive"]
    assert rclone_remote_names(tmp_path / "missing.conf") == []


def test_head_remote_resolution(tmp_path: Path, monkeypatch) -> None:
    from oral_coach.assess.gate import drive_remote, head_remote, rclone_conf_path

    monkeypatch.delenv("ORAL_ASSESS_HEAD_REMOTE", raising=False)
    one = _conf(tmp_path, "[gdrive]\ntoken = x\n", "one.conf")
    two = _conf(tmp_path, "[a]\ntype = drive\n[b]\ntype = drive\n", "two.conf")
    assert head_remote(one) == "gdrive:oral-coach/models/assess"
    assert head_remote(two) == "gdrive:oral-coach/models/assess"  # ambiguous -> default name
    assert head_remote(tmp_path / "none.conf") == "gdrive:oral-coach/models/assess"
    assert drive_remote("/oral-coach/models", conf=_conf(tmp_path, "[autolab]\n", "x.conf")) == "autolab:oral-coach/models"
    monkeypatch.setenv("ORAL_ASSESS_HEAD_REMOTE", "other:custom/dir")
    assert head_remote(one) == "other:custom/dir"
    # config path: ORAL_RCLONE_CONF > RCLONE_CONFIG > /dev/shm/.autolab_rclone.conf
    monkeypatch.setenv("ORAL_RCLONE_CONF", str(one))
    monkeypatch.setenv("RCLONE_CONFIG", str(two))
    assert rclone_conf_path() == one
    monkeypatch.delenv("ORAL_RCLONE_CONF")
    assert rclone_conf_path() == two
    monkeypatch.delenv("RCLONE_CONFIG")
    assert str(rclone_conf_path()) == "/dev/shm/.autolab_rclone.conf"


def test_colab_scripts_default_to_the_config_remote(tmp_path: Path, monkeypatch) -> None:
    import importlib.util

    conf = _conf(tmp_path, "[gdrive]\ntoken = SECRET\n")
    monkeypatch.setenv("ORAL_RCLONE_CONF", str(conf))
    monkeypatch.delenv("ORAL_ASSESS_HEAD_REMOTE", raising=False)
    spec2 = importlib.util.spec_from_file_location("colab_assess_job_r", REPO / "tools" / "colab_assess_job.py")
    job = importlib.util.module_from_spec(spec2)
    assert spec2.loader is not None
    spec2.loader.exec_module(job)
    assert job.head_remote() == "gdrive:oral-coach/models/assess"
