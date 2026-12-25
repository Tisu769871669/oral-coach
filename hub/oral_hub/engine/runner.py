"""colab-autolab adapter (docs/protocol.md §3). Never ``approved=True``, never ``stop_all=True``.

The ``AutolabConfig`` is cloned in memory with ``max_wall_hours = 2.3`` (the VM-side launcher
kills the job at 2.3 h even if every other guard fails); the on-disk config is untouched.
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Protocol

MAX_WALL_HOURS = 2.3
PROJECT = "oral-coach"
REQUESTER = "oral-hub"
ENGINE_COMMAND = "cd /content/work/code && python -u -m oral_coach.engine"
ACTIVE_STATUSES = {"queued", "starting", "provisioning", "preparing", "running", "smoke_running"}


class RunnerLike(Protocol):
    def submit(self, snapshot_dir: str) -> dict[str, Any]: ...
    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]: ...
    def load_state(self, job_id: str) -> dict[str, Any] | None: ...
    def reconcile(self, job_id: str) -> dict[str, Any] | None: ...
    def stop(self, job_id: str) -> dict[str, Any]: ...
    def has_monitor(self, job_id: str) -> bool: ...


class AutolabRunner:
    """Wraps ``colab_autolab.runner.ExperimentRunner`` (shared COLAB_AUTOLAB_HOME, same locks)."""

    def __init__(self, autolab_src: str | None = None, *, runner: Any = None) -> None:
        if autolab_src and Path(autolab_src).is_dir():
            src = str(Path(autolab_src).resolve())
            if src not in sys.path:
                sys.path.insert(0, src)
            # Detached supervisors inherit the environment, never the parent's sys.path.
            paths = os.environ.get("PYTHONPATH", "").split(os.pathsep)
            if src not in paths:
                os.environ["PYTHONPATH"] = os.pathsep.join([src, *paths]) if any(paths) else src
        if runner is None:
            from colab_autolab.config import load_config  # type: ignore[import-not-found]
            from colab_autolab.runner import ExperimentRunner  # type: ignore[import-not-found]

            cfg = copy.deepcopy(load_config())
            cfg.max_wall_hours = MAX_WALL_HOURS
            runner = ExperimentRunner(cfg)
        self._r = runner
        self._running_since: dict[tuple[str, str], float] = {}

    def keepalive_failure(self, job: dict[str, Any], now: float) -> str | None:
        """Only running phases start a supervisor. A PID alone does not prove kernel contact."""
        cfg = self._r.cfg
        jid, session = job.get("job_id"), job.get("session_name")
        if not jid or not session or not cfg.keepalive_enabled:
            return None
        key = (jid, session)
        if job.get("status") not in ("running", "smoke_running"):
            self._running_since.pop(key, None)
            return None
        since = self._running_since.setdefault(key, now)
        # Default watchdog: 4 x 30 s covers reconnects and several runner polls
        # (25 s each). Pulse mode deliberately sleeps between kernel calls.
        grace = max(120, 4 * cfg.keepalive_heartbeat_sec)
        if now - since < grace:
            return None
        directory = Path(cfg.jobs_dir) / jid
        try:
            status = json.loads((directory / "keepalive_status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "keepalive_failed"
        if not isinstance(status, dict) or status.get("session_name") != session:
            return "keepalive_failed"
        if status.get("state") == "dead":  # supervisor confirmed both 404 and assignment loss
            return "vm_lost"
        last = status.get("last_heartbeat_at")
        if isinstance(last, (float, int)) and not isinstance(last, bool):
            if cfg.keepalive_mode == "pulse":
                grace += cfg.keepalive_pulse_interval_sec
            # A remote reconcile can take several seconds after the tick sampled now.
            if -60 <= now - last <= grace:
                return None
        elif last is not None:
            return "keepalive_failed"
        if status.get("state") == "reconnecting" and _repeated_404(directory, last or since, now):
            return "vm_lost"
        return "keepalive_failed"

    def submit(self, snapshot_dir: str) -> dict[str, Any]:
        try:
            subprocess.run([sys.executable, "-B", "-c", "import colab_autolab.supervisor"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=15, check=True)
        except (OSError, subprocess.SubprocessError):
            return {"accepted": False, "reason": "keepalive_preflight_failed",
                    "message": "保活预检失败：子进程无法导入 colab_autolab.supervisor，请检查 PYTHONPATH 和依赖。未提交 Colab 作业。"}
        return self._r.run_experiment(
            project=PROJECT,
            task_type="inference",
            command=ENGINE_COMMAND,
            local_code_dir=snapshot_dir,
            preferred_gpu="L4",
            estimated_hours=2.2,
            vram_gb_needed=22,
            ram_gb_needed=40,
            max_cu_budget=15,
            approved=False,
            wait=False,
            requester=REQUESTER,
            notify=False,
        )

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self._r.list_jobs(limit=limit))

    def load_state(self, job_id: str) -> dict[str, Any] | None:
        st = self._r.load_state(job_id)
        return st.to_dict() if st is not None else None

    def reconcile(self, job_id: str) -> dict[str, Any] | None:
        st = self._r.reconcile_job_status(job_id)
        return st.to_dict() if st is not None else None

    def stop(self, job_id: str) -> dict[str, Any]:
        if not job_id:
            raise ValueError("job_id required")  # stop_all is never used by oral-hub
        return self._r.stop_job(job_id=job_id)

    def has_monitor(self, job_id: str) -> bool:
        threads = getattr(self._r, "_active_threads", {}) or {}
        th = threads.get(job_id)
        return bool(th is not None and th.is_alive())


def _repeated_404(directory: Path, since: float, now: float) -> bool:
    """Classify an expired heartbeat using only recent supervisor reconnects.

    A single missing file proves nothing. Interleaved transport failures are
    common and do not imply recovery. A new heartbeat resets the window.
    """
    try:
        with (directory / "keepalive.log").open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 16384))
            tail = f.read(16384)
    except OSError:
        return False
    hits = [float(t) for t in re.findall(
        rb"(?m)^(\d{1,12}\.\d{3}) reconnecting ProxyRequestError http=404\n", tail
    ) if max(since, now - 150) < float(t) <= now]
    return len(hits) >= 3 and hits[-1] - hits[0] >= 15 and now - hits[-1] <= 60
