#!/usr/bin/env python3
"""One-shot Colab L4 job: speechocean762 -> GOP feature dumps (GPU) -> GOPT-lite head -> Drive.

Runs unattended (colab-autolab ExperimentRunner or a Colab terminal):

1. install the assessment deps (``uv pip install --system``; torch comes with Colab);
2. download the full speechocean762 (HF ``mispeech/speechocean762``, CC BY 4.0, ~650 MB);
3. for every phoneme model (default lv-60 *and* xlsr-53): run ``tools/bench_assess.py`` on
   the full train and test splits on the GPU with ``--dump`` (also yields speed / VRAM /
   GOP-baseline correlations);
4. train a head per model with ``tools/train_assess_head.py`` (CPU, fixed seed) and pick the
   model whose head scores best on the *dev* split (never on test);
5. write everything to Drive ``oral-coach/models/assess/``: the head ``<version>/`` dirs,
   ``recommended.json`` (which phoneme model the engine should load) and a report under
   ``reports/<stamp>/`` (bench JSONs, head metrics, ``REPORT.md``).

Output goes to ``--drive-dir`` when Drive is mounted (notebook), otherwise to
``--rclone-remote`` with the runner's short-lived rclone config (headless). Local copies
stay in ``--work`` (under ``$AUTOLAB_OUT_DIR`` the launcher syncs them to Drive too).

Usage (runner)::

    python -u tools/colab_assess_job.py --work $AUTOLAB_OUT_DIR/assess_job \\
        --rclone-remote gdrive:oral-coach/models/assess   # default: the remote in the runner's config

Usage (Colab notebook / terminal, Drive mounted)::

    python -u tools/colab_assess_job.py --drive-dir /content/drive/MyDrive/oral-coach/models/assess
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oral_coach.assess.gate import head_remote, rclone_conf_path  # noqa: E402  (stdlib only)
MODELS = {
    "lv60": "facebook/wav2vec2-lv-60-espeak-cv-ft",
    "xlsr": "facebook/wav2vec2-xlsr-53-espeak-cv-ft",
}
DEPS = ["transformers>=4.45,<5", "phonemizer-fork>=3.3", "espeakng-loader>=0.2", "soundfile>=0.12", "pyarrow>=14",
        "huggingface-hub>=0.25,<1.0"]


def log(msg: str) -> None:
    print(f"[assess-job {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def run(cmd: list[str], *, cwd: Path | None = None, check: bool = True) -> int:
    log(">> " + " ".join(cmd))
    rc = subprocess.run(cmd, cwd=cwd, check=False).returncode
    if check and rc != 0:
        raise SystemExit(f"command failed ({rc}): {' '.join(cmd[:4])} ...")
    return rc


def install(skip: bool) -> None:
    if skip:
        return
    if not shutil.which("uv"):
        run([sys.executable, "-m", "pip", "install", "-q", "uv"], check=False)
    cmd = ["uv", "pip", "install", "--system", "-q", *DEPS] if shutil.which("uv") else [
        sys.executable, "-m", "pip", "install", "-q", *DEPS]
    run(cmd)


def download_dataset(data_dir: Path) -> None:
    from huggingface_hub import hf_hub_download

    data_dir.mkdir(parents=True, exist_ok=True)
    for split in ("train", "test"):
        target = data_dir / f"{split}.parquet"
        if target.is_file():
            continue
        src = hf_hub_download("mispeech/speechocean762", f"data/{split}-00000-of-00001.parquet", repo_type="dataset")
        shutil.copy(src, target)
        log(f"downloaded {split}: {target.stat().st_size / 1e6:.0f} MB")


def bench(model_id: str, split: str, work: Path, args: argparse.Namespace) -> tuple[Path, Path]:
    tag = model_id.split("/")[-1]
    dump = work / f"{split}_{tag}.jsonl"
    rep = work / f"bench_{split}_{tag}.json"
    if dump.is_file() and rep.is_file() and not args.force:
        return dump, rep
    cmd = [sys.executable, "-u", str(ROOT / "tools" / "bench_assess.py"), "--split", split, "--limit", str(args.limit),
           "--data-dir", str(work / "data"), "--models", model_id, "--device", args.device,
           "--dump", str(dump), "--json-out", str(rep)]
    run(cmd)
    return dump, rep


def train_head(model_id: str, train_dump: Path, test_dump: Path, heads: Path, work: Path, seed: int) -> dict[str, Any]:
    tag = model_id.split("/")[-1]
    out_json = work / f"head_{tag}.json"
    run([sys.executable, "-u", str(ROOT / "tools" / "train_assess_head.py"), "--train", str(train_dump),
         "--test", str(test_dump), "--phoneme-model", model_id, "--out", str(heads), "--seed", str(seed),
         "--json-out", str(out_json)])
    return json.loads(out_json.read_text(encoding="utf-8"))


def publish(src_heads: Path, report_dir: Path, args: argparse.Namespace) -> str:
    if args.drive_dir:
        dst = Path(args.drive_dir)
        dst.mkdir(parents=True, exist_ok=True)
        for d in src_heads.iterdir():
            target = dst / d.name
            if d.is_dir() and not target.exists():
                shutil.copytree(d, target)
            elif d.is_file():
                shutil.copy(d, target)
        shutil.copytree(report_dir, dst / "reports" / report_dir.name, dirs_exist_ok=True)
        return str(dst)
    if args.rclone_remote:
        conf = rclone_conf_path()
        base = ["rclone", "--config", str(conf)] if conf.is_file() else ["rclone"]
        run(base + ["copy", str(src_heads), args.rclone_remote])
        run(base + ["copy", str(report_dir), f"{args.rclone_remote}/reports/{report_dir.name}"])
        return args.rclone_remote
    return str(src_heads)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", default=os.environ.get("AUTOLAB_OUT_DIR", "/content") + "/assess_job")
    ap.add_argument("--models", nargs="+", default=list(MODELS), choices=list(MODELS))
    ap.add_argument("--limit", type=int, default=0, help="utterances per split (0 = all 2500)")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--seed", type=int, default=762)
    ap.add_argument("--drive-dir", default=None, help="mounted Drive dir, e.g. /content/drive/MyDrive/oral-coach/models/assess")
    ap.add_argument("--rclone-remote", default=None,
                    help="headless: Drive dir for the heads; 'auto' = $ORAL_ASSESS_HEAD_REMOTE or the only remote in "
                         "the runner's rclone config + :oral-coach/models/assess")
    ap.add_argument("--skip-install", action="store_true")
    ap.add_argument("--force", action="store_true", help="re-run benches even if dumps exist")
    args = ap.parse_args(argv)
    if args.rclone_remote == "auto":
        args.rclone_remote = head_remote()

    t0 = time.time()
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    install(args.skip_install)
    download_dataset(work / "data")
    heads = work / "heads"
    heads.mkdir(exist_ok=True)
    summary: dict[str, Any] = {"started": time.strftime("%Y-%m-%d %H:%M:%S"), "models": {}}
    for key in args.models:
        model_id = MODELS[key]
        tb = time.time()
        train_dump, train_rep = bench(model_id, "train", work, args)
        test_dump, test_rep = bench(model_id, "test", work, args)
        bench_s = time.time() - tb
        head = train_head(model_id, train_dump, test_dump, heads, work, args.seed)
        summary["models"][key] = {
            "phoneme_model": model_id,
            "bench_minutes": round(bench_s / 60, 1),
            "bench_test": json.loads(test_rep.read_text(encoding="utf-8"))[0],
            "head_dir": Path(head["dir"]).name,
            "head_arch": head["arch"],
            "head_dev_score": max(head["dev_scores"].values()),
            "head_test": head["test"],
            "head_verdict": head["verdict"],
        }
        log(f"{key}: head {head['arch']} test {json.dumps(head['test'])} verdict {head['verdict']['pronunciation']}")
    best = max(summary["models"], key=lambda k: summary["models"][k]["head_dev_score"])  # chosen on dev only
    summary["recommended"] = {"phoneme_model": MODELS[best], "head": summary["models"][best]["head_dir"],
                              "validated": summary["models"][best]["head_verdict"]["pronunciation"]}
    (heads / "recommended.json").write_text(json.dumps(summary["recommended"], indent=2) + "\n", encoding="utf-8")
    summary["minutes_total"] = round((time.time() - t0) / 60, 1)
    report_dir = work / "reports" / time.strftime("%Y%m%d-%H%M%S")
    report_dir.mkdir(parents=True, exist_ok=True)
    for f in work.glob("*.json"):
        shutil.copy(f, report_dir / f.name)
    (report_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (report_dir / "REPORT.md").write_text(render(summary), encoding="utf-8")
    where = publish(heads, report_dir, args)
    log(f"done in {summary['minutes_total']} min; published to {where}; recommended {summary['recommended']}")
    print(json.dumps(summary["recommended"]))
    return 0


def render(summary: dict[str, Any]) -> str:
    lines = ["# speechocean762 assessment job", "", f"started {summary['started']}, total {summary.get('minutes_total')} min", ""]
    lines += ["| model | GOP sent acc | GOP word | GOP phone | head arch | head sent acc | head word | head phone | head fluency | validated | model ms/utt | peak VRAM MB |",
              "| :-- | --: | --: | --: | :-- | --: | --: | --: | --: | :-- | --: | --: |"]

    def f(x: Any) -> str:
        return f"{x:.3f}" if isinstance(x, float) else ("—" if x is None else str(x))

    for key, m in summary["models"].items():
        b = m["bench_test"]
        c = b.get("correlation", {})
        h = m["head_test"]
        lines.append(f"| {key} | {f(c.get('sentence_accuracy_pcc'))} | {f(c.get('word_accuracy_pcc'))} | "
                     f"{f(c.get('phone_score_pcc'))} | {m['head_arch']} | {f(h.get('sentence_accuracy_pcc'))} | "
                     f"{f(h.get('word_accuracy_pcc'))} | {f(h.get('phone_pcc'))} | {f(h.get('sentence_fluency_pcc'))} | "
                     f"{m['head_verdict']['pronunciation']} | {f(b.get('speed_ms', {}).get('model', {}).get('mean'))} | "
                     f"{f(b.get('gpu_memory_mb', {}).get('peak_allocated'))} |")
    lines += ["", f"recommended: `{summary['recommended']}` (chosen on the dev split)", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
