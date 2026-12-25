"""Should this engine run pronunciation assessment?  ``ORAL_ASSESS=auto|1|0`` (stdlib only).

``auto`` (the default) turns assessment on only when it can produce *validated* scores:

1. a GPU with enough memory for the Coach (or Duplex) models **plus** the ~1.3 GB phoneme
   model (thresholds below, rationale in docs/scoring.md);
2. the small files of ``oral-coach/models/assess/`` on Drive -- ``recommended.json`` and
   every ``<version>/head.json``, ``metrics.json``, ``head.npz`` (a few hundred KB, never the
   1.3 GB phoneme model) -- contain a head that

   * was trained for the phoneme model the engine would load (``ORAL_ASSESS_MODEL``, else
     ``recommended.json``, else the default), with the current feature version;
   * matches its ``metrics.json`` (sha256 of ``head.npz``);
   * passes :func:`oral_coach.assess.validation.verdict` on the **full** test split
     (``enough_data``) for all four scores: sentence / word / phone accuracy **and** fluency.

Only then are the assessment deps installed, the phoneme model downloaded and the head
loaded (``validated=true``). Otherwise the engine computes the Whisper-timestamp fluency
metrics only. ``ORAL_ASSESS=1`` / ``0`` force it on / off (``1`` keeps the old behaviour:
newest head that passes the pronunciation gate, else local GOP scores, ``validated=false``).

This module runs in the engine's bootstrap stage before numpy / torch exist: stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from oral_coach.assess.validation import verdict
from oral_coach.assess.versions import DEFAULT_PHONEME_MODEL, FEATURE_VERSION

DECISION_ENV = "ORAL_ASSESS_DECISION"  # bootstrap -> serve (exec keeps os.environ)
SMALL_FILES = ("recommended.json", "*/head.json", "*/metrics.json", "*/head.npz")

# Memory budget (docs/scoring.md): resident models + the phoneme model + a safety margin.
COACH_GB = 13.0  # Qwen3-14B Q4 + KV cache + llama.cpp buffers + faster-whisper
DUPLEX_GB = 15.6  # Moshi bf16 (Coach models are unloaded while Duplex runs)
ASSESS_GB = 1.3  # wav2vec2-large fp16 + activations + torch CUDA context
MARGIN_GB = 1.0

MESSAGES = {
    "forced_on": "ORAL_ASSESS=1：强制开启",
    "forced_off": "ORAL_ASSESS=0：强制关闭",
    "validated_head": "Drive 上有在完整 test 集上验证通过的评分头",
    "no_gpu": "没有 GPU",
    "vram": "显存不够同时放下对话模型和评测模型",
    "no_heads": "Drive 上没有评分头",
    "model_mismatch": "评分头不是为这个音素模型训练的",
    "not_full_test": "评分头只在部分 test 数据上评估过",
    "below_threshold": "评分头在完整 test 集上没过门槛",
    "invalid_head": "评分头文件不完整或和指标文件对不上",
    "download_failed": "音素模型下载失败",
    "load_failed": "评测模型加载失败（依赖导入或模型加载出错）",
}


@dataclass(frozen=True)
class AssessDecision:
    enabled: bool
    mode: str  # "auto" | "on" | "off"
    reason: str  # key of MESSAGES
    phoneme_model: str | None = None
    head_version: str | None = None
    vram_gb: float | None = None
    needed_gb: float | None = None
    detail: str = ""

    @property
    def message(self) -> str:
        return MESSAGES.get(self.reason, self.reason)

    def public(self) -> dict[str, Any]:
        """For stage messages, ``/api/config`` and ``/engine/status`` (no paths, no secrets)."""
        return {"enabled": self.enabled, "mode": self.mode, "reason": self.reason, "message": self.message,
                "phoneme_model": self.phoneme_model, "head_version": self.head_version,
                "validated": bool(self.enabled and self.head_version and self.reason == "validated_head"),
                "detail": self.detail}

    def summary_zh(self) -> str:
        state = "开" if self.enabled else "关（只算流利度）"
        extra = f"，{self.head_version}" if self.head_version and self.enabled else ""
        return f"发音评测：{state}——{self.message}{extra}"

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str | None) -> "AssessDecision | None":
        try:
            data = json.loads(raw or "")
            return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})  # type: ignore[arg-type]
        except (ValueError, TypeError, KeyError):
            return None


def parse_mode(raw: str | None) -> str:
    v = (raw or "").strip().lower()
    if v in ("", "auto"):
        return "auto"
    if v in ("1", "true", "yes", "on"):
        return "on"
    return "off"


def needed_vram_gb(duplex: bool) -> float:
    """Total GPU memory (``nvidia-smi`` total) needed to add the phoneme model safely."""
    return round((DUPLEX_GB if duplex else COACH_GB) + ASSESS_GB + MARGIN_GB, 1)


def recommended_model(root: Path) -> str | None:
    """Phoneme model picked by tools/colab_assess_job.py (``<root>/recommended.json``)."""
    try:
        data = json.loads((root / "recommended.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get("phoneme_model") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value.startswith("facebook/wav2vec2-") else None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def inspect_head_dir(directory: str | Path, *, phoneme_model: str) -> dict[str, Any]:
    """Metadata checks of one ``<version>/`` dir without loading weights.

    ``{"ok": bool, "code": ..., "reason": ..., "version": ..., "verdict": ..., "metrics": ...}``;
    ``ok`` means consistent files and the *pronunciation* gate passed (what ``ORAL_ASSESS=1``
    needs); ``auto`` additionally requires ``verdict["fluency"]``.
    """
    d = Path(directory)
    info: dict[str, Any] = {"dir": str(d), "ok": False, "code": "invalid_head", "reason": ""}
    try:
        cfg = json.loads((d / "head.json").read_text(encoding="utf-8"))
        metrics = json.loads((d / "metrics.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        info["reason"] = f"missing/invalid head.json or metrics.json: {type(exc).__name__}"
        return info
    info["version"] = cfg.get("version", d.name)
    if cfg.get("feature_version") != FEATURE_VERSION:
        info["reason"] = f"feature version {cfg.get('feature_version')} != {FEATURE_VERSION}"
        return info
    if cfg.get("phoneme_model") != phoneme_model:
        info.update(code="model_mismatch", reason=f"trained for {cfg.get('phoneme_model')}, scorer uses {phoneme_model}")
        return info
    try:
        digest = _sha256(d / "head.npz")
    except OSError:
        info["reason"] = "head.npz missing"
        return info
    if metrics.get("head_sha256") != digest:
        info["reason"] = "metrics.json does not belong to this head.npz"
        return info
    test = metrics.get("test") or {}
    v = verdict(test, str(metrics.get("test_split", "")), int(test.get("n_utterances") or 0))
    info.update(metrics=test, verdict=v, inventory_hash=cfg.get("inventory_hash"))
    if not v["enough_data"]:
        info.update(code="not_full_test", reason=(
            f"not validated on the full test split ({v['n_utterances']} < {v['thresholds']['min_utterances']} utterances)"))
        return info
    if not v["pronunciation"]:
        info.update(code="below_threshold", reason="test metrics below the thresholds")
        return info
    info.update(ok=True, code="validated_head", reason="")
    return info


def version_dirs(root: Path) -> list[Path]:
    """``<version>/`` dirs, newest first (versions start with a timestamp)."""
    if not root.is_dir():
        return []
    return sorted((p for p in root.iterdir() if p.is_dir() and (p / "head.json").is_file()),
                  key=lambda p: p.name, reverse=True)


def decide(
    raw_mode: str | None,
    *,
    head_root: Path,
    vram_gb: float | None,
    duplex: bool,
    model_override: str | None = None,
    fetch: Callable[[Path], bool] | None = None,
) -> AssessDecision:
    mode = parse_mode(raw_mode)
    if mode == "off":
        return AssessDecision(False, mode, "forced_off")
    if mode == "on":
        return AssessDecision(True, mode, "forced_on", phoneme_model=model_override or None)
    need = needed_vram_gb(duplex)
    if not vram_gb or vram_gb <= 0:
        return AssessDecision(False, mode, "no_gpu", needed_gb=need)
    if vram_gb < need:
        return AssessDecision(False, mode, "vram", vram_gb=vram_gb, needed_gb=need,
                              detail=f"{vram_gb:.1f} GB < {need:.1f} GB ({'Duplex' if duplex else 'Coach'})")
    if fetch is not None and not version_dirs(head_root):
        fetch(head_root)
    model = model_override or recommended_model(head_root) or DEFAULT_PHONEME_MODEL
    base = {"phoneme_model": model, "vram_gb": vram_gb, "needed_gb": need}
    dirs = version_dirs(head_root)
    if not dirs:
        return AssessDecision(False, mode, "no_heads", **base)
    first_problem: dict[str, Any] | None = None
    for d in dirs:
        info = inspect_head_dir(d, phoneme_model=model)
        if info["ok"] and info["verdict"]["fluency"]:
            return AssessDecision(True, mode, "validated_head", head_version=info.get("version") or d.name, **base)
        if info["ok"]:  # pronunciation passed but fluency did not: auto needs all four
            info = dict(info, code="below_threshold", reason="fluency below the threshold")
        if first_problem is None or (first_problem["code"] == "model_mismatch" and info["code"] != "model_mismatch"):
            first_problem = info
    assert first_problem is not None
    return AssessDecision(False, mode, first_problem["code"], head_version=first_problem.get("version"),
                          detail=str(first_problem.get("reason") or "")[:200], **base)


AUTOLAB_RCLONE_CONF = "/dev/shm/.autolab_rclone.conf"  # written by the colab-autolab launcher on the VM
DEFAULT_REMOTE_NAME = "gdrive"
HEAD_REMOTE_PATH = "oral-coach/models/assess"
_SECTION_RE = re.compile(r"^\s*\[([A-Za-z0-9_.@ -]+)\]\s*$")


def rclone_conf_path() -> Path:
    """``$ORAL_RCLONE_CONF`` (tests / overrides) > ``$RCLONE_CONFIG`` > the runner's VM config."""
    if os.environ.get("ORAL_RCLONE_CONF"):
        return Path(os.environ["ORAL_RCLONE_CONF"])
    return Path(os.environ.get("RCLONE_CONFIG") or AUTOLAB_RCLONE_CONF)


def rclone_remote_names(conf: Path) -> list[str]:
    """Remote names = the ``[section]`` header lines of an rclone config.

    The file holds OAuth tokens: only header lines are matched, nothing else is kept, logged,
    copied or returned.
    """
    names: list[str] = []
    try:
        with open(conf, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = _SECTION_RE.match(line)
                if m:
                    names.append(m.group(1).strip())
    except OSError:
        return []
    return names


def drive_remote(path: str, *, override: str | None = None, conf: Path | None = None) -> str:
    """``<remote>:<path>``: ``override`` > the only remote in the rclone config > ``gdrive``."""
    if override:
        return override
    names = rclone_remote_names(conf or rclone_conf_path())
    if len(names) == 1:
        name = names[0]
    else:
        name = DEFAULT_REMOTE_NAME
    return f"{name}:{path.lstrip('/')}"


def head_remote(conf: Path | None = None) -> str:
    """Drive dir of the GOPT-lite heads: ``$ORAL_ASSESS_HEAD_REMOTE`` or ``<remote>:oral-coach/models/assess``."""
    return drive_remote(HEAD_REMOTE_PATH, override=os.environ.get("ORAL_ASSESS_HEAD_REMOTE"), conf=conf)


def fetch_small_files(local_root: Path, *, run: Callable[[list[str]], int] | None = None,
                      log: Callable[[str], None] = print) -> bool:
    """Headless: copy only the small head files of Drive ``oral-coach/models/assess`` with the
    runner's short-lived rclone config (:func:`rclone_conf_path`, remote from :func:`head_remote`)."""
    import shutil
    import subprocess

    conf = rclone_conf_path()
    if not (shutil.which("rclone") and conf.is_file()):
        log("  [assess] no rclone config: cannot read heads from Drive")
        return False
    remote = head_remote(conf)
    local_root.mkdir(parents=True, exist_ok=True)

    def _default(cmd: list[str]) -> int:
        try:
            return subprocess.run(cmd, check=False, capture_output=True, timeout=120).returncode
        except (OSError, subprocess.SubprocessError):
            return 1

    cmd = ["rclone", "--config", str(conf), "copy", remote, str(local_root), "--max-size", "5M"]
    for pat in SMALL_FILES:
        cmd += ["--include", pat]
    ok = (run or _default)(cmd) == 0
    log(f"  [assess] head files from Drive ({remote}): {'ok' if ok else 'failed'}")
    return ok
