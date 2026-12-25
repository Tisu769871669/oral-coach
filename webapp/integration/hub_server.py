"""The REAL oral-hub for the browser integration test (webapp/integration/run.sh).

Everything is production code (``oral_hub.app.build_hub`` / ``create_app``, uvicorn, one worker)
except three test doubles, all local:

* engine control: ``ItRunner`` stands in for colab-autolab. ``submit()`` gets the real snapshot dir
  (with the real ``oral_engine.env``) and hands engine_id + tokens to the fake engine
  (``node dev/fake_hub.mjs --engine-only``), which then plays the Colab side of docs/protocol.md §4
  against this hub (stage / register / heartbeat / ingest). No Colab job, no CU.
* Drive: ``hub/tests/fake_rclone.py`` under the temp dir (rclone is never really called).
* http on 127.0.0.1 → dev mode: cookie without ``Secure``, engine URL ``http://127.0.0.1:<port>``,
  CSP ``connect-src`` names the fake engine instead of ``https://*.gradio.live``.

No passphrase is configured: the hub starts in the first-run “待设置” state and writes the one-time
setup code to ``<data>/setup_code.txt`` (0600), which the Playwright test reads. Nothing secret is
printed. Usage (run.sh does this):

    hub/.venv/bin/python webapp/integration/hub_server.py --root <tmp> --port 8801 --engine-port 8803
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "hub"))

import uvicorn  # noqa: E402

from oral_hub import assets  # noqa: E402
from oral_hub.app import build_hub, create_app  # noqa: E402
from oral_hub.config import DEFAULT_CSP, Settings  # noqa: E402
from oral_hub.rclone import Rclone  # noqa: E402

log = logging.getLogger("it_hub")


def _post(url: str, body: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - 127.0.0.1 only
        return json.loads(r.read() or b"{}")


class ItRunner:
    """RunnerLike (oral_hub/engine/runner.py) backed by the local fake engine instead of Colab."""

    def __init__(self, engine_origin: str, hub_origin: str) -> None:
        self.engine = engine_origin
        self.hub = hub_origin
        self.jobs: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()
        self.n = 0

    def submit(self, snapshot_dir: str) -> dict[str, Any]:
        snap = Path(snapshot_dir)
        env = dict(line.split("=", 1) for line in (snap / "oral_engine.env").read_text().splitlines() if "=" in line)
        assert (snap / "oral_coach" / "engine" / "hub_client.py").is_file(), "snapshot has no engine code"
        with self.lock:
            self.n += 1
            job = {"job_id": f"job_it_{self.n}", "session_name": f"al-it{self.n}", "project": "oral-coach",
                   "requester": "oral-hub", "status": "running", "exit_code": None,
                   "drive_run_path": f"gdrive:Colab_AutoLab/runs/oral-coach_job_it_{self.n}"}
            self.jobs[job["job_id"]] = job
        # what the VM-side engine does with oral_engine.env: the fake engine boots with the same values
        threading.Thread(target=self._boot, args=(env,), daemon=True).start()
        return {"accepted": True, "mode": "async", "job": dict(job)}

    def _boot(self, env: dict[str, str]) -> None:
        try:
            _post(self.engine + "/__dev/boot", {"engine_id": env["ORAL_ENGINE_ID"], "session_token": env["ORAL_SESSION_TOKEN"],
                                                "client_token": env["ORAL_CLIENT_TOKEN"], "hub_url": self.hub})
        except Exception as exc:  # noqa: BLE001
            log.warning("fake engine boot failed: %s", exc)

    def _engine_state(self) -> str:
        try:
            return str(_post(self.engine + "/__dev/state").get("state"))
        except Exception:  # noqa: BLE001
            return "unreachable"

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        return [self.load_state(j) or {} for j in list(self.jobs)][:limit]

    def load_state(self, job_id: str) -> dict[str, Any] | None:
        job = self.jobs.get(job_id)
        if job is None:
            return None
        if job["status"] == "running" and self._engine_state() == "off":  # the engine process exited
            job.update(status="succeeded", exit_code=0, summary="engine exited")
        return dict(job)

    def reconcile(self, job_id: str) -> dict[str, Any] | None:
        return self.load_state(job_id)

    def stop(self, job_id: str) -> dict[str, Any]:
        assert job_id, "stop_all must never be used"
        job = self.jobs.get(job_id)
        if job is not None and job["status"] == "running":
            job.update(status="stopped", exit_code=-15)
            try:
                _post(self.engine + "/__dev/kill")  # the VM goes away
            except Exception:  # noqa: BLE001
                pass
        return {"mode": "stop_job"}

    def has_monitor(self, job_id: str) -> bool:
        return job_id in self.jobs


def prepare_assets(settings: Settings) -> list[dict[str, Any]]:
    """Your own avatar packs, else the drawn test pack (+ optional Live2D) → the hub's normal build step."""
    src = settings.assets_dir / "src"
    packs = Path(os.environ.get("OC_AVATAR_DIR") or REPO / "webapp" / "dev" / "avatars")
    for cid in ("maple", "iris", "sage"):
        pack = packs / cid if (packs / cid / "manifest.json").is_file() else REPO / "tests/fixtures/sprite2d/testpack"
        shutil.copytree(pack, src / cid, dirs_exist_ok=True)
    live2d, core = os.environ.get("OC_LIVE2D_DIR"), os.environ.get("OC_CUBISM_CORE")
    if live2d and core and Path(live2d).is_dir() and Path(core).is_file():
        shutil.copytree(live2d, src / "tide", dirs_exist_ok=True)
        (src / assets.VENDOR).mkdir(parents=True, exist_ok=True)
        shutil.copy2(core, src / assets.VENDOR / assets.CORE_NAME)
    return assets.sync(settings, fetch=False)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="temp dir for data / backups / fake Drive")
    ap.add_argument("--port", type=int, default=8801)
    ap.add_argument("--engine-port", type=int, default=8803)
    ap.add_argument("--webapp", default=str(REPO / "webapp" / "dist"))
    ap.add_argument("--pid-file")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = Path(args.root)
    hub_origin = f"http://127.0.0.1:{args.port}"
    engine_origin = f"http://127.0.0.1:{args.engine_port}"
    sys.path.insert(0, str(REPO / "hub"))
    from tests.conftest import make_fake_rclone  # the hub test suite's fake Drive

    csp = DEFAULT_CSP.replace("connect-src 'self' https://*.gradio.live wss://*.gradio.live",
                              f"connect-src 'self' {engine_origin}")
    assert csp != DEFAULT_CSP
    settings = Settings(
        public_origin=hub_origin, host="127.0.0.1", port=args.port, data_dir=root / "data",
        backup_dir=root / "backups", webapp_dir=Path(args.webapp), repo_dir=REPO,
        password_hash="", shared_secret="",  # first-run setup state; manual notebooks off
        cookie_secure=False, dev=True, csp=csp, engine_auto=True,
        engine_url_re=rf"^{engine_origin.replace('.', chr(92) + '.')}/?$",
        rclone_bin=str(make_fake_rclone(root / "drive")), background=True,
    )
    for item in prepare_assets(settings):
        log.info("assets: %s %s", item.get("character"), item.get("status"))
    hub = build_hub(settings, runner=ItRunner(engine_origin, hub_origin), rclone=Rclone(settings.rclone_bin))
    if args.pid_file:
        Path(args.pid_file).write_text(str(os.getpid()), encoding="utf-8")
    try:
        uvicorn.run(create_app(settings, hub=hub), host="127.0.0.1", port=args.port, workers=1,
                    proxy_headers=False, server_header=False, log_level="warning", timeout_graceful_shutdown=3)
    finally:
        if args.pid_file:
            Path(args.pid_file).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
