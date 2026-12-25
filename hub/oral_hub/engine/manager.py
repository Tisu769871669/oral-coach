"""Engine lifecycle on the hub side: start / stop / manual connect, callbacks, watchdog, reconcile.

Cost safety (docs/protocol.md §3):

* one engine at a time; ``start`` is idempotent under an in-process lock and the colab-autolab
  submission runs in a background thread (it checks the CU balance and uploads code);
* ``approved=False`` and ``max_wall_hours=2.3`` live in :mod:`oral_hub.engine.runner`;
* on every hub start :meth:`EngineManager.reconcile_on_startup` stops orphan oral-hub jobs;
* the watchdog stops jobs past ``deadline + 10 min``, silent for 3 min, stuck starting for
  an hour, or not stopped 4 min after a stop request; ``stop_job`` is only ever called with a
  ``job_id`` (never ``stop_all``).
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

from oral_hub.config import Settings
from oral_hub.db import Database
from oral_hub.engine.events import Broadcaster
from oral_hub.engine.probe import EngineHttp, normalize_engine_url
from oral_hub.engine.runner import ACTIVE_STATUSES, PROJECT, REQUESTER, RunnerLike
from oral_hub.rclone import Rclone
from oral_hub.util import ApiError, dumps, iso, loads, new_token, new_ulid, now_iso, parse_iso, sha256_hex

log = logging.getLogger("oral_hub.engine")

ENGINE_STAGES = ("gpu", "deps", "weights", "warmup", "ready", "stopping", "stopped", "error")
STAGE_TO_STATE = {"queue": "starting", "gpu": "starting", "deps": "starting", "weights": "starting",
                  "warmup": "warming", "ready": "ready", "stopping": "stopping", "stopped": "off", "error": "error"}
STAGE_ORDER = ("queue", "gpu", "deps", "weights", "warmup", "ready")
STAGE_ETA_S = {"queue": 60, "gpu": 30, "deps": 150, "weights": 150, "warmup": 90}
ENGINE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
NONCE_RE = re.compile(r"^[0-9A-Za-z_-]{16,64}$")
HMAC_WINDOW_S = 300
SHOW_ENDED_STATE_S = 1800
DEFAULT_SNAPSHOT_EXCLUDE = ("oral_coach/web/models/*", "*/__pycache__/*", "*.pyc")
VM_LOST_MESSAGE = "与 Colab 的连接已中断，云端会话可能已被回收。请稍后重新启动引擎"


def _runner_reports_loss(job: dict[str, Any]) -> bool:
    # Only match the runner's own terminal diagnostics. Never forward raw exceptions to the UI.
    summary = str(job.get("summary") or "")
    return job.get("status") == "lost" or (
        job.get("status") == "failed" and (
            "远端状态持续 HTTP 404 且服务端已无该会话" in summary
            or "活跃会话列表中已无" in summary
        )
    )


def derive_client_token(secret: str, engine_id: str) -> str:
    """Manual mode (docs/protocol.md §2): base64url_nopad(HMAC-SHA256(secret, "oral-coach/client/v1|" + id))."""
    msg = f"oral-coach/client/v1|{engine_id}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def hmac_signature(secret: str, ts: str, nonce: str, method: str, path_with_query: str, body: bytes) -> str:
    msg = "\n".join([ts, nonce, method.upper(), path_with_query, hashlib.sha256(body).hexdigest()])
    return hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()


class EngineManager:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: Broadcaster,
        *,
        runner: RunnerLike | None = None,
        rclone: Rclone | None = None,
        http: EngineHttp | None = None,
        clock: Callable[[], float] = time.time,
        inline: bool = False,
    ) -> None:
        self.s = settings
        self.db = db
        self.events = events
        self.runner = runner
        self.rclone = rclone
        self.http = http or EngineHttp()
        self.clock = clock
        self.inline = inline  # tests: run "background" work synchronously
        self.hub_started_ts = clock()
        self.outbox: Any = None  # set by the app (OutboxImporter)
        self._lock = threading.RLock()
        self._submission_lock = threading.Lock()
        self._submitting: set[str] = set()
        self._retry_reconcile_at: float | None = None
        self._stopping_jobs: set[str] = set()
        self._notified: dict[str, set[str]] = {}
        self._last_poll: dict[str, float] = {}
        self._env_attempt: dict[str, float] = {}
        self._threads: list[threading.Thread] = []
        self._last_manual_scan = 0.0

    # ================================================================ helpers
    def _bg(self, fn: Callable[..., Any], *args: Any) -> None:
        if self.inline:
            try:
                fn(*args)
            except Exception:  # noqa: BLE001
                log.exception("background task failed")
            return

        def runner() -> None:
            try:
                fn(*args)
            except Exception:  # noqa: BLE001
                log.exception("background task failed")
            finally:
                self.db.close_thread()

        t = threading.Thread(target=runner, daemon=True, name=f"engine-{getattr(fn, '__name__', 'task')}")
        with self._lock:
            self._threads = [x for x in self._threads if x.is_alive()] + [t]
            t.start()

    def join_background(self, timeout: float = 5.0) -> None:
        with self._lock:
            threads = list(self._threads)
        deadline = time.monotonic() + timeout
        for t in threads:
            t.join(max(0, deadline - time.monotonic()))

    def row(self, engine_id: str) -> dict[str, Any] | None:
        r = self.db.one("SELECT * FROM engine_runs WHERE engine_id=?", (engine_id,))
        return dict(r) if r else None

    def open_run(self) -> dict[str, Any] | None:
        r = self.db.one("SELECT * FROM engine_runs WHERE ended_ts IS NULL ORDER BY created_at DESC LIMIT 1")
        return dict(r) if r else None

    def latest_run(self) -> dict[str, Any] | None:
        r = self.db.one("SELECT * FROM engine_runs ORDER BY created_at DESC LIMIT 1")
        return dict(r) if r else None

    def _update(self, engine_id: str, *, publish: bool = True, **cols: Any) -> None:
        if not cols:
            return
        sets = ", ".join(f"{k}=?" for k in cols)
        with self.db.tx() as c:
            c.execute(f"UPDATE engine_runs SET {sets} WHERE engine_id=?", (*cols.values(), engine_id))
        if publish:
            self.publish_status()

    def publish_status(self) -> None:
        self.events.publish({"type": "status", **self.snapshot()})

    def notice(self, code: str, message: str, *, level: str = "info", engine_id: str | None = None,
               once: bool = False) -> None:
        if once and engine_id:
            seen = self._notified.setdefault(engine_id, set())
            if code in seen:
                return
            seen.add(code)
        self.events.publish({"type": "notice", "level": level, "code": code, "message": message,
                             "engine_id": engine_id})

    def client_token_for(self, run: dict[str, Any]) -> str | None:
        if run["mode"] == "manual":
            return derive_client_token(self.s.shared_secret, run["engine_id"]) if self.s.shared_secret else None
        return run.get("client_token")

    # ================================================================ snapshot
    def snapshot(self) -> dict[str, Any]:
        now = self.clock()
        run = self.open_run()
        if run is None:
            last = self.latest_run()
            if (last and last["ended_ts"] and now - last["ended_ts"] < SHOW_ENDED_STATE_S
                    and (last["state"] in ("busy", "error") or last["end_reason"] == "vm_lost")):
                run = last
        base: dict[str, Any] = {
            "engine_id": None, "mode": None, "state": "off", "stage": None, "progress": None, "message": None,
            "eta_s": None, "stages": [], "gpu": None, "engine_url": None, "started_at": None, "deadline": None,
            "expires_at": None, "idle_s": None, "idle_shutdown_in_s": None, "hard_remaining_s": None,
            "conversation_state": None, "active_session": None, "last_heartbeat_at": None, "capabilities": None,
            "error": None, "busy": None, "can_start": True, "can_stop": False, "server_time": iso(now),
        }
        if run is None:
            return base
        is_open = run["ended_ts"] is None
        hb = loads(run.get("heartbeat_json"), {}) or {}
        info = loads(run.get("info_json"), {}) or {}
        err = loads(run.get("error_json"), None)
        state = run["state"] if is_open else run["state"]
        stage = run["stage"]
        stages: list[dict[str, Any]] = []
        eta = None
        if is_open and state in ("starting", "warming"):
            cur = STAGE_ORDER.index(stage) if stage in STAGE_ORDER else 0
            eta = 0.0
            for i, name in enumerate(STAGE_ORDER[:-1]):
                entry: dict[str, Any] = {"stage": name}
                if i < cur:
                    entry["status"] = "done"
                elif i == cur:
                    p = run.get("progress") if run.get("progress") is not None else 0.0
                    left = STAGE_ETA_S[name] * (1.0 - float(p))
                    entry.update(status="active", progress=run.get("progress"), eta_s=int(left))
                    eta += left
                else:
                    entry.update(status="pending", eta_s=STAGE_ETA_S[name])
                    eta += STAGE_ETA_S[name]
                stages.append(entry)
            eta = int(eta)
        base.update(
            engine_id=run["engine_id"], mode=run["mode"], state=state, stage=stage, progress=run.get("progress"),
            message=run.get("message"), eta_s=eta, stages=stages, gpu=run.get("gpu") or info.get("gpu"),
            engine_url=run.get("engine_url") if is_open else None,
            started_at=iso(run["started_ts"]), deadline=iso(run["deadline_ts"]), expires_at=iso(run["expires_ts"]),
            idle_s=hb.get("idle_s") if is_open else None,
            idle_shutdown_in_s=hb.get("idle_shutdown_in_s") if is_open else None,
            hard_remaining_s=int(max(0.0, run["deadline_ts"] - now)) if is_open else None,
            conversation_state=hb.get("conversation_state") if is_open else None,
            active_session=hb.get("active_session") if is_open else None,
            last_heartbeat_at=iso(run["last_heartbeat_ts"]) if run.get("last_heartbeat_ts") else None,
            capabilities=info.get("capabilities"),
            error={k: v for k, v in (err or {}).items() if k in ("code", "message", "reasons")} if err else None,
            busy={"holder": err.get("holder"), "eta": err.get("eta")} if (err and state == "busy") else None,
            can_start=not is_open, can_stop=is_open and state != "stopping",
        )
        return base

    def connection(self) -> dict[str, Any]:
        run = self.open_run()
        now = self.clock()
        if (run is None or not run.get("engine_url") or run["state"] not in ("ready", "warming", "reconnecting", "starting")
                or now >= run["expires_ts"]):
            raise ApiError(409, "engine_not_ready", "引擎还没就绪")
        token = self.client_token_for(run)
        if not token:
            raise ApiError(409, "engine_not_ready", "引擎令牌不可用")
        info = loads(run.get("info_json"), {}) or {}
        return {"engine_id": run["engine_id"], "engine_url": run["engine_url"], "client_token": token,
                "expires_at": iso(run["expires_ts"]), "mode": run["mode"], "capabilities": info.get("capabilities")}

    # ================================================================ start
    def start(self) -> tuple[int, dict[str, Any]]:
        with self._lock:
            run = self.open_run()
            if run is not None:
                if run["state"] == "stopping":
                    raise ApiError(409, "engine_stopping", "上一台引擎正在关机，请稍等")
                return 200, {"ok": True, "engine_id": run["engine_id"], "state": run["state"], "stage": run["stage"],
                             "existing": True}
            if self.runner is None:
                raise ApiError(503, "engine_auto_unavailable", "服务器没有配置 colab-autolab，只能手动连接")
            now = self.clock()
            eid = new_ulid(now)
            session_token, client_token = new_token(), new_token()
            while client_token == session_token:
                client_token = new_token()
            with self.db.tx() as c:
                c.execute(
                    "INSERT INTO engine_runs(engine_id, mode, state, stage, progress, message, session_token_hash, "
                    "client_token, created_at, started_ts, deadline_ts, expires_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (eid, "auto", "starting", "queue", None, "排队中：正在向 Colab 申请 L4", sha256_hex(session_token),
                     client_token, now_iso(), now, now + self.s.hard_limit_s, now + self.s.token_ttl_s),
                )
            self._submitting.add(eid)
        self.publish_status()
        self._bg(self._submit, eid, session_token, client_token, now)
        return 202, {"ok": True, "engine_id": eid, "state": "starting", "stage": "queue", "existing": False}

    def build_snapshot(self, env_text: str) -> Path:
        """Temp dir with only ``oral_coach/`` (git-tracked files), ``pyproject.toml``, ``oral_engine.env``."""
        self.s.tmp_dir.mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix="engine_snapshot_", dir=str(self.s.tmp_dir)))
        repo = self.s.repo_dir
        excludes = tuple(x.strip() for x in os.environ.get("ORAL_HUB_SNAPSHOT_EXCLUDE", "").split(",") if x.strip()) \
            or DEFAULT_SNAPSHOT_EXCLUDE
        files: list[str]
        try:
            out = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "oral_coach"], capture_output=True,
                                 timeout=30, check=True).stdout
            files = [f for f in out.decode("utf-8").split("\0") if f]
        except (OSError, subprocess.SubprocessError):
            files = [str(p.relative_to(repo)) for p in (repo / "oral_coach").rglob("*") if p.is_file()]
        for rel in files:
            if any(fnmatch.fnmatch(rel, pat) for pat in excludes):
                continue
            src = repo / rel
            if not src.is_file():
                continue
            dst = root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        shutil.copy2(repo / "pyproject.toml", root / "pyproject.toml")
        env_path = root / "oral_engine.env"
        fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(env_text)
        return root

    def _env_text(self, eid: str, session_token: str, client_token: str, started: float) -> str:
        return (f"ORAL_ENGINE_ID={eid}\nORAL_SESSION_TOKEN={session_token}\nORAL_CLIENT_TOKEN={client_token}\n"
                f"ORAL_STARTED_AT={int(started)}\nORAL_EXPIRES_AT={int(started + self.s.token_ttl_s)}\n"
                f"ORAL_HUB_URL={self.s.public_origin}\n")

    def _submit(self, eid: str, session_token: str, client_token: str, started: float) -> None:
        try:
            with self._submission_lock:
                run = self.row(eid)
                if run and run["stop_requested_ts"] is not None:
                    self._end(eid, state="off", stage="stopped", reason="stop_requested")
                elif run and run["ended_ts"] is None:
                    self._submit_locked(eid, session_token, client_token, started)
        finally:
            with self._lock:
                self._submitting.discard(eid)

    def _submit_locked(self, eid: str, session_token: str, client_token: str, started: float) -> None:
        assert self.runner is not None
        snap: Path | None = None
        try:
            snap = self.build_snapshot(self._env_text(eid, session_token, client_token, started))
            res = self.runner.submit(str(snap))
        except Exception as exc:  # noqa: BLE001
            log.warning("engine submit failed: %s", type(exc).__name__)
            self._end(eid, state="error", stage="error", reason="start_failed",
                      error={"code": "start_failed", "message": f"提交 Colab 作业失败（{type(exc).__name__}）"})
            return
        finally:
            if snap is not None:
                shutil.rmtree(snap, ignore_errors=True)
        if res.get("accepted"):
            job = res.get("job") or {}
            self._update(eid, job_id=job.get("job_id"), session_name=job.get("session_name"),
                         drive_run_path=job.get("drive_run_path"), submitted_ts=self.clock(),
                         message="已提交，等待 Colab 分配 L4")
            run = self.row(eid)
            if run and run["ended_ts"] is not None:
                self._force_stop(eid, "late_submit")
                self._delete_env_file(eid)
            elif run and run.get("stop_requested_ts"):
                self._force_stop(eid, "stop_requested")
            return
        reason = res.get("reason")
        if reason == "concurrency_limit":
            holder, eta = self._holder(res)
            msg = f"GPU 正被“{holder}”占用" + (f"，预计 {eta} 空出来" if eta else "")
            self._end(eid, state="busy", stage="error", reason="busy",
                      error={"code": "busy", "message": msg, "holder": holder, "eta": eta})
            self.notice("busy", msg, level="warn", engine_id=eid)
        elif reason == "approval_required":
            plan = res.get("plan") or {}
            reasons = [str(r) for r in (plan.get("approval_reasons") or [])]
            msg = "colab-autolab 审批红线拦下了这次启动" + ("：" + "；".join(reasons) if reasons else "")
            self._end(eid, state="error", stage="error", reason="approval_required",
                      error={"code": "approval_required", "message": msg, "reasons": reasons})
            self.notice("error", msg, level="error", engine_id=eid)
        else:
            msg = str(res.get("message") or reason or "提交失败")[:300]
            code = "keepalive_preflight_failed" if reason == "keepalive_preflight_failed" else "start_failed"
            self._end(eid, state="error", stage="error", reason=code, error={"code": code, "message": msg})
            self.notice("error", msg, level="error", engine_id=eid)

    def _holder(self, res: dict[str, Any]) -> tuple[str, str | None]:
        names = [s.get("name") for s in (res.get("active_sessions") or []) if isinstance(s, dict)]
        try:
            jobs = self.runner.list_jobs(100) if self.runner else []
        except Exception:  # noqa: BLE001
            jobs = []
        for job in jobs:
            if job.get("session_name") in names and job.get("status") in ACTIVE_STATUSES:
                start = parse_iso(job.get("started_at") or job.get("created_at"))
                hours = job.get("estimated_hours")
                eta = iso(start + timedelta(hours=float(hours))) if start and hours else None
                return str(job.get("project") or "其他任务"), eta
        return "其他任务", None

    # ================================================================ stop / end
    def stop(self, reason: str = "user") -> tuple[int, dict[str, Any]]:
        with self._lock:
            run = self.open_run()
            if run is None:
                return 200, {"ok": True, "state": "off"}
            if run["state"] == "stopping":
                return 202, {"ok": True, "state": "stopping"}
            self._update(run["engine_id"], publish=False, state="stopping", stop_requested_ts=self.clock(),
                         stop_reason=reason[:40], message="正在收尾：复盘回传后关机")
        self.publish_status()
        self._bg(self._graceful_stop, run["engine_id"])
        return 202, {"ok": True, "state": "stopping"}

    def _graceful_stop(self, eid: str) -> None:
        run = self.row(eid)
        if run is None or run["ended_ts"] is not None:
            return
        token = self.client_token_for(run)
        ok = False
        if run.get("engine_url") and token:
            ok = self.http.shutdown(run["engine_url"], token)
        if not ok:
            if run["mode"] == "auto":
                if run.get("job_id"):
                    self._force_stop(eid, "shutdown_unreachable")
                # no job yet: _submit stops it as soon as the job is accepted
            else:
                self._end(eid, state="off", stage="stopped", reason="manual_unreachable")

    def _force_stop(self, eid: str, why: str) -> None:
        """Only mark a forced stop complete after the runner confirms it."""
        run = self.row(eid)
        if run is None:
            return
        if run["mode"] != "auto" or not run.get("job_id"):
            if run["ended_ts"] is None:
                self._end(eid, state="off", stage="stopped", reason=why)
            return
        self._stop_job_quiet(run["job_id"], why, eid)

    def _end(self, eid: str, *, state: str, stage: str, reason: str, error: dict[str, Any] | None = None) -> None:
        run = self.row(eid)
        if run is None or run["ended_ts"] is not None:
            return
        now = self.clock()
        cols: dict[str, Any] = {"ended_ts": now, "end_reason": reason[:60], "state": state, "stage": stage}
        if error is not None:
            cols["error_json"] = dumps(error)
            cols["message"] = error.get("message")
        if not run["hub_saved"]:
            cols["outbox_next_ts"] = now + 90
        self._update(eid, **cols)
        if reason == "vm_lost":
            self.notice("error", VM_LOST_MESSAGE, level="error", engine_id=eid, once=True)
        elif state == "off":
            self.notice("stopped", "对话引擎已关机", engine_id=eid, once=True)
        if run["mode"] == "auto" and run.get("drive_run_path") and not run["env_file_deleted"]:
            self._bg(self._delete_env_file, eid)

    # ================================================================ manual
    def manual_connect(self, engine_url: Any, engine_id: Any) -> dict[str, Any]:
        if not self.s.shared_secret:
            raise ApiError(503, "engine_manual_unavailable", "服务器没有配置共享密钥，不能手动连接")
        if not isinstance(engine_id, str) or not ENGINE_ID_RE.match(engine_id.strip()):
            raise ApiError(400, "invalid_engine_id", "engine_id 格式不对")
        engine_id = engine_id.strip()
        url = normalize_engine_url(engine_url, self.s.engine_url_pattern, strict=not self.s.dev)
        if url is None:
            raise ApiError(400, "invalid_engine_url", "只接受 https://<子域名>.gradio.live 这样的地址：子域名只有一级，小写字母、数字，中间可以有连字符")
        run = self.open_run()
        if run is not None and run["engine_id"] != engine_id:
            raise ApiError(409, "engine_busy", "已经有一台引擎在运行，请先关掉它")
        token = derive_client_token(self.s.shared_secret, engine_id)
        ok, why, data = self.http.probe(url, token, engine_id)
        if not ok:
            raise ApiError(502, "probe_failed", "连不上这个地址，或者 engine_id 不对", detail=why)
        state, stage = ("ready", "ready") if data.get("ready") else ("warming", "warmup")
        with self._lock:
            run = self.open_run()
            now = self.clock()
            if run is None:
                with self.db.tx() as c:
                    c.execute(
                        "INSERT INTO engine_runs(engine_id, mode, state, stage, message, engine_url, created_at, "
                        "started_ts, deadline_ts, expires_ts, registered_ts, ready_ts, last_heartbeat_ts) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(engine_id) DO UPDATE SET "
                        "engine_url=excluded.engine_url, ended_ts=NULL, state=excluded.state, stage=excluded.stage",
                        (engine_id, "manual", state, stage, "手动连接", url, now_iso(), now, now + self.s.hard_limit_s,
                         now + self.s.token_ttl_s, now, now if state == "ready" else None, now),
                    )
            elif run["mode"] != "manual":
                raise ApiError(409, "engine_busy", "已经有一台引擎在运行，请先关掉它")
            else:
                self._update(engine_id, publish=False, engine_url=url, registered_ts=now, last_heartbeat_ts=now)
        self.publish_status()
        return self.snapshot()

    # ================================================================ callbacks
    def authenticate(self, *, method: str, path_with_query: str, headers: dict[str, str],
                     body: bytes) -> tuple[str, dict[str, Any] | None, str]:
        """Returns ``(engine_id, run_or_None, auth_mode)``; raises 401 on any failure."""
        eid = (headers.get("x-engine-id") or "").strip()
        if not ENGINE_ID_RE.match(eid):
            raise ApiError(401, "unauthorized", "缺少或错误的 X-Engine-Id")
        auth = headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
            run = self.row(eid)
            if (run is None or run["mode"] != "auto" or not run.get("session_token_hash") or not token
                    or not hmac.compare_digest(sha256_hex(token), run["session_token_hash"])):
                raise ApiError(401, "unauthorized", "回调令牌不对")
            return eid, run, "bearer"
        if headers.get("x-oc-signature"):
            if not self.s.shared_secret:
                raise ApiError(401, "unauthorized", "服务器没有配置共享密钥")
            ts, nonce, sig = headers.get("x-oc-timestamp", ""), headers.get("x-oc-nonce", ""), headers["x-oc-signature"]
            try:
                t = int(ts)
            except ValueError:
                raise ApiError(401, "unauthorized", "签名时间戳不对") from None
            now = self.clock()
            if abs(now - t) > HMAC_WINDOW_S or not NONCE_RE.match(nonce):
                raise ApiError(401, "unauthorized", "签名已过期")
            expected = hmac_signature(self.s.shared_secret, ts, nonce, method, path_with_query, body)
            if not sig.isascii() or not hmac.compare_digest(expected, sig.strip().lower()):
                raise ApiError(401, "unauthorized", "签名不对")
            try:
                with self.db.tx() as c:
                    c.execute("INSERT INTO hmac_nonces(nonce, engine_id, expires_ts) VALUES (?,?,?)",
                              (nonce, eid, now + 2 * HMAC_WINDOW_S))
            except sqlite3.IntegrityError:
                raise ApiError(401, "replay", "重复的请求（nonce 已用过）") from None
            run = self.row(eid)
            if run is not None and run["mode"] != "manual":
                raise ApiError(401, "unauthorized", "自动启动的引擎必须用 Bearer")
            return eid, run, "hmac"
        raise ApiError(401, "unauthorized", "缺少回调鉴权")

    def require_active(self, run: dict[str, Any] | None, *, ingest: bool = False) -> dict[str, Any]:
        now = self.clock()
        if run is None:
            raise ApiError(409, "engine_not_active", "不认识这台引擎")
        if now >= run["expires_ts"]:
            raise ApiError(409, "engine_not_active", "这台引擎的令牌已过期")
        if run["ended_ts"] is not None and not (ingest and now - run["ended_ts"] < 900):
            raise ApiError(409, "engine_not_active", "这台引擎已经结束")
        return run

    def ensure_manual_run(self, eid: str, run: dict[str, Any] | None, auth_mode: str,
                          body: dict[str, Any]) -> dict[str, Any] | None:
        """A signed manual notebook announces itself: create its run if nothing else is running."""
        if run is not None or auth_mode != "hmac":
            return run
        with self._lock:
            other = self.open_run()
            if other is not None:
                return None
            now = self.clock()
            limits = body.get("limits") if isinstance(body.get("limits"), dict) else {}
            started = parse_iso(limits.get("started_at"))
            started_ts = started.timestamp() if started and abs(now - started.timestamp()) < 6 * 3600 else now
            with self.db.tx() as c:
                c.execute(
                    "INSERT INTO engine_runs(engine_id, mode, state, stage, message, created_at, started_ts, deadline_ts, "
                    "expires_ts) VALUES (?,?,?,?,?,?,?,?,?)",
                    (eid, "manual", "starting", "gpu", "笔记本引擎启动中", now_iso(), started_ts,
                     started_ts + self.s.hard_limit_s, started_ts + self.s.token_ttl_s),
                )
        return self.row(eid)

    def on_stage(self, run: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        stage = body.get("stage")
        if stage not in ENGINE_STAGES:
            raise ApiError(400, "invalid_request", "未知的 stage")
        eid = run["engine_id"]
        now = self.clock()
        progress = body.get("progress")
        progress = max(0.0, min(1.0, float(progress))) if isinstance(progress, (int, float)) and not isinstance(progress, bool) else None
        message = str(body.get("message") or "")[:300] or None
        detail = body.get("detail") if isinstance(body.get("detail"), dict) else {}
        cols: dict[str, Any] = {"stage": stage, "progress": progress, "message": message, "last_stage_ts": now}
        if stage == "stopped":
            sessions = detail.get("sessions") if isinstance(detail.get("sessions"), list) else None
            saved = bool(sessions) and all(isinstance(s, dict) and s.get("hub_saved") for s in sessions)
            if sessions == [] or saved:
                cols["hub_saved"] = 1
            self._update(eid, publish=False, **cols)
            self._end(eid, state="off", stage="stopped", reason=str(detail.get("reason") or "stopped"))
            self._maybe_release(eid)
            return {"ok": True}
        if stage == "error":
            code = str(detail.get("code") or "engine_error")[:40]
            self._update(eid, publish=False, **cols)
            self._end(eid, state="error", stage="error", reason=code,
                      error={"code": code, "message": message or "引擎启动失败"})
            self.notice("error", message or "引擎出错了", level="error", engine_id=eid)
            self._maybe_release(eid)
            return {"ok": True}
        if run["state"] != "stopping" or stage == "stopping":
            cols["state"] = STAGE_TO_STATE[stage]
        if stage == "ready" and not run.get("ready_ts"):
            cols["ready_ts"] = now
        self._update(eid, **cols)
        if stage == "gpu" and run["mode"] == "auto":
            self._bg(self._delete_env_file, eid)
        if stage == "ready":
            self.notice("ready", "对话引擎已就绪", engine_id=eid, once=True)
        return {"ok": True}

    def _maybe_release(self, eid: str) -> None:
        """After the engine says stopped/error: make sure the VM is released if no runner thread watches it."""
        run = self.row(eid)
        if run and run["mode"] == "auto" and run.get("job_id") and self.runner is not None:
            try:
                monitored = self.runner.has_monitor(run["job_id"])
            except Exception:  # noqa: BLE001
                monitored = False
            if not monitored:
                self._bg(self._release_after_exit, eid)

    def _release_after_exit(self, eid: str) -> None:
        run = self.row(eid)
        if run is None or run.get("runner_stop_ts") or self.runner is None:
            return
        self._stop_job_quiet(run["job_id"], "engine_exit", eid)

    def on_register(self, run: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        eid = run["engine_id"]
        url = normalize_engine_url(body.get("engine_url"), self.s.engine_url_pattern, strict=not self.s.dev)
        if url is None:
            raise ApiError(400, "invalid_engine_url", "engine_url 必须是 https://<id>.gradio.live（id 是一个 DNS 标签：小写字母、数字，中间可以有连字符，不能有点号）")
        token = self.client_token_for(run)
        if not token:
            raise ApiError(409, "engine_not_active", "没有这台引擎的浏览器令牌")
        ok, why, _ = self.http.probe(url, token, eid)
        if not ok:
            log.info("register probe failed for %s: %s", eid, why)
            raise ApiError(502, "probe_failed", "hub 回探引擎失败", detail=why)
        info = {k: body.get(k) for k in ("versions", "capabilities", "limits", "auth_mode", "gpu") if k in body}
        self._update(eid, engine_url=url, gpu=str(body.get("gpu") or "")[:80] or None, info_json=dumps(info),
                     registered_ts=self.clock(), last_heartbeat_ts=self.clock())
        return {"ok": True}

    def on_heartbeat(self, run: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        eid = run["engine_id"]
        keep = ("stage", "warmup", "idle_s", "idle_timeout_s", "idle_shutdown_in_s", "last_activity", "hard_limit_s",
                "hard_remaining_s", "deadline", "extendable", "shutting_down", "shutdown_reason", "conversation_state",
                "mode", "rtf", "active_session", "gpu_mem_used_mb")
        hb = {k: body.get(k) for k in keep if k in body}
        cols: dict[str, Any] = {"last_heartbeat_ts": self.clock(), "heartbeat_json": dumps(hb)}
        stage = body.get("stage")
        if run["state"] != "stopping":
            if stage in STAGE_TO_STATE and stage not in ("stopped", "error"):
                cols["stage"] = stage
                cols["state"] = STAGE_TO_STATE[stage]
                if stage == "ready" and not run.get("ready_ts"):
                    cols["ready_ts"] = self.clock()
            elif run["state"] == "reconnecting":
                cols["state"] = STAGE_TO_STATE.get(run["stage"], "ready")
        self._update(eid, **cols)
        idle_in = body.get("idle_shutdown_in_s")
        seen = self._notified.setdefault(eid, set())
        if isinstance(idle_in, (int, float)):
            if idle_in <= 130 and not body.get("shutting_down"):
                self.notice("idle_warning", "已经 13 分钟没说话，2 分钟后自动复盘并关机", level="warn",
                            engine_id=eid, once=True)
            elif idle_in > 300:
                seen.discard("idle_warning")
        hard_left = body.get("hard_remaining_s")
        if isinstance(hard_left, (int, float)) and hard_left <= 130:
            self.notice("max_duration_warning", "本次引擎快满 2 小时，即将结束并复盘", level="warn",
                        engine_id=eid, once=True)
        resp: dict[str, Any] = {"ok": True}
        if run["state"] == "stopping" or run.get("stop_requested_ts"):
            resp["action"] = "stop"
        return resp

    # ================================================================ drive housekeeping
    def _delete_env_file(self, eid: str) -> None:
        run = self.row(eid)
        if run is None or run["env_file_deleted"] or not run.get("drive_run_path") or self.rclone is None:
            return
        self._env_attempt[eid] = self.clock()
        path = f"{run['drive_run_path'].rstrip('/')}/code/oral_engine.env"
        if self.rclone.delete_quiet(path):
            self._update(eid, publish=False, env_file_deleted=1)
        else:
            log.warning("could not delete the engine env file on Drive yet (will retry)")

    # ================================================================ watchdog
    def tick(self) -> None:
        now = self.clock()
        if self._retry_reconcile_at is not None and now >= self._retry_reconcile_at:
            self._retry_reconcile_at = None
            self._bg(self.reconcile_on_startup)
        for entry in self.db.all("SELECT key,value FROM kv WHERE key GLOB 'pending_stop:*'"):
            pending = loads(entry["value"], {})
            if now >= pending["retry"]:
                self._bg(self._stop_job_quiet, entry["key"].split(":", 1)[1], pending["why"], pending["eid"])
        for r in self.db.all("SELECT * FROM engine_runs WHERE ended_ts IS NULL"):
            try:
                self._check_open_run(dict(r), now)
            except Exception:  # noqa: BLE001
                log.exception("watchdog check failed")
        for r in self.db.all(
            "SELECT * FROM engine_runs WHERE ended_ts IS NOT NULL AND ((mode='auto' AND env_file_deleted=0 AND "
            "drive_run_path IS NOT NULL) OR (hub_saved=0 AND outbox_checked=0)) ORDER BY ended_ts DESC LIMIT 20"
        ):
            run = dict(r)
            if run["mode"] == "auto" and not run["env_file_deleted"] and run.get("drive_run_path"):
                if now - self._env_attempt.get(run["engine_id"], 0) > 300 and now - run["ended_ts"] < 7 * 86400:
                    self._bg(self._delete_env_file, run["engine_id"])
            if (not run["hub_saved"] and not run["outbox_checked"] and run.get("outbox_next_ts")
                    and run["outbox_next_ts"] <= now and self.outbox is not None):
                checks = run["outbox_checks"] + 1
                self._update(run["engine_id"], publish=False, outbox_checks=checks, outbox_next_ts=now + 600,
                             outbox_checked=1 if checks >= 6 else 0)
                self._bg(self.outbox.scan_run, run["engine_id"])
        if self.outbox is not None and self.s.shared_secret and now - self._last_manual_scan > 600:
            self._last_manual_scan = now
            self._bg(self.outbox.scan_manual)
        with self.db.tx() as c:
            c.execute("DELETE FROM hmac_nonces WHERE expires_ts < ?", (now,))

    def _vm_lost(self, run: dict[str, Any], *, release: bool) -> None:
        """Report loss promptly. Persist cleanup before releasing the UI from a slow stop_job."""
        eid, jid = run["engine_id"], run["job_id"]
        with self._lock:
            current = self.row(eid)
            if (not current or current["ended_ts"] is not None or current["job_id"] != jid
                    or current["state"] == "stopping" or self.db.kv_get("pending_stop:" + jid)):
                return
            if release:
                self.db.kv_set("pending_stop:" + jid, dumps({"eid": eid, "why": "vm_lost", "retry": 0}))
            self._end(eid, state="off", stage="stopped", reason="vm_lost",
                      error={"code": "vm_lost", "message": VM_LOST_MESSAGE})
        if release:
            self._bg(self._force_stop, eid, "vm_lost")

    def _check_open_run(self, run: dict[str, Any], now: float) -> None:
        eid = run["engine_id"]
        auto = run["mode"] == "auto"
        if auto and run.get("job_id") and self.db.kv_get("pending_stop:" + run["job_id"]):
            return
        try:
            if auto and run.get("job_id") and self.runner is not None:
                last = self._last_poll.get(eid, 0.0)
                monitored = self.runner.has_monitor(run["job_id"])
                if now - last >= (30 if monitored else 60):
                    self._last_poll[eid] = now
                    st = self.runner.load_state(run["job_id"]) if monitored else self.runner.reconcile(run["job_id"])
                    if st is None:
                        raise LookupError("missing job state")
                    if _runner_reports_loss(st) and run["state"] != "stopping":
                        self._vm_lost(run, release=not monitored or bool(st.get("detached_monitor")))
                        return
                    if st.get("status") not in ACTIVE_STATUSES or (not monitored and st.get("exit_code") is not None):
                        if not monitored:
                            self._force_stop(eid, f"job_{st.get('status')}")
                        else:
                            failed = st.get("status") in ("failed", "lost", "error")
                            self._end(eid, state="error" if failed and run["state"] != "stopping" else "off",
                                      stage="error" if failed else "stopped", reason=f"job_{st.get('status')}",
                                      error={"code": "job_" + str(st.get("status")),
                                             "message": "Colab 作业意外结束，请稍后重新启动引擎"}
                                      if failed else None)
                        return
                    check = getattr(self.runner, "keepalive_failure", None)
                    failure = check(st, now) if check and run["state"] != "stopping" else None
                    if failure:
                        if failure == "vm_lost":
                            self._vm_lost(run, release=True)
                        else:
                            self._bg(self._force_stop, eid, "keepalive_failed")
                        return
        except Exception as exc:
            log.warning("watchdog poll failed: %s", type(exc).__name__)
        if run["state"] == "stopping" and run.get("stop_requested_ts") and now - run["stop_requested_ts"] > self.s.stop_grace_s:
            self._stop_or_end(run, "stop_timeout")
            return
        if now > run["deadline_ts"] + self.s.deadline_grace_s or now >= run["expires_ts"]:
            self._stop_or_end(run, "deadline")
            return
        if not run.get("ready_ts") and run["state"] != "stopping" and now - run["started_ts"] > self.s.startup_timeout_s:
            self._update(eid, publish=False, error_json=dumps({"code": "startup_timeout", "message": "引擎启动超时"}))
            self._stop_or_end(run, "startup_timeout")
            return
        if run.get("registered_ts") or run.get("last_heartbeat_ts"):
            seen = max(run.get("last_heartbeat_ts") or 0.0, run.get("registered_ts") or 0.0, self.hub_started_ts)
            silent = now - seen
            if silent > self.s.heartbeat_dead_s:
                self._stop_or_end(run, "no_heartbeat")
            elif silent > self.s.heartbeat_stale_s and run["state"] in ("ready", "warming", "starting"):
                self._update(eid, state="reconnecting", message="和引擎失联，正在等它重连")

    def _stop_or_end(self, run: dict[str, Any], why: str) -> None:
        if run["mode"] == "auto" and run.get("job_id"):
            self._bg(self._force_stop, run["engine_id"], why)
        else:
            self._end(run["engine_id"], state="off", stage="stopped", reason=why)
            if run["mode"] == "auto":
                # The runner may have accepted the submission since tick read the row.
                # If it commits even later, _submit_locked sees ended_ts and releases it.
                current = self.row(run["engine_id"])
                if current and current["job_id"]:
                    self._bg(self._force_stop, run["engine_id"], why)

    # ================================================================ reconcile
    def reconcile_on_startup(self) -> dict[str, Any]:
        """Stop orphan oral-hub jobs and close DB runs whose job is gone."""
        # Only submission and reconciliation need the same critical section.
        # Status, stop and start responses remain available during slow runner I/O.
        with self._submission_lock:
            return self._reconcile_locked()

    def _reconcile_locked(self) -> dict[str, Any]:
        report: dict[str, Any] = {"stopped": [], "ended": [], "adopted": []}
        if self.runner is None:
            for r in self.db.all("SELECT * FROM engine_runs WHERE ended_ts IS NULL AND mode='auto'"):
                self._end(r["engine_id"], state="error", stage="error", reason="hub_restarted",
                          error={"code": "lost", "message": "hub 重启时没有 colab-autolab，无法确认这台引擎"})
                report["ended"].append(r["engine_id"])
            return report
        now = self.clock()
        try:
            # The adapter enumerates local state files before applying its limit.
            # A busy shared ledger must not hide an older oral-hub orphan.
            jobs = self.runner.list_jobs(2**31 - 1)
            self._retry_reconcile_at = None
        except Exception as exc:  # noqa: BLE001
            log.warning("reconcile: list_jobs failed: %s", type(exc).__name__)
            self._retry_reconcile_at = now + 60
            return report
        open_runs = {r["job_id"]: dict(r) for r in self.db.all(
            "SELECT * FROM engine_runs WHERE ended_ts IS NULL AND mode='auto' AND job_id IS NOT NULL")}
        for job in jobs:
            if job.get("project") != PROJECT or job.get("requester") != REQUESTER:
                continue  # never touch other people's jobs
            if job.get("status") not in ACTIVE_STATUSES:
                continue
            jid = job.get("job_id")
            run = open_runs.get(jid)
            if not jid:
                continue
            if run is None:
                if self._stop_job_quiet(jid, "orphan"):
                    report["stopped"].append(jid)
                continue
            st = None
            try:
                st = self.runner.reconcile(jid)
            except Exception:  # noqa: BLE001
                pass
            finished = st is not None and (st.get("status") not in ACTIVE_STATUSES or st.get("exit_code") is not None)
            if st and _runner_reports_loss(st) and run["state"] != "stopping":
                self._vm_lost(run, release=True)
                report["ended"].append(run["engine_id"])
            elif finished or now > run["deadline_ts"] + self.s.deadline_grace_s or now >= run["expires_ts"]:
                if self._stop_job_quiet(jid, "reconciled", run["engine_id"]):
                    report["stopped"].append(jid)
            else:
                report["adopted"].append(jid)
        for r in self.db.all("SELECT * FROM engine_runs WHERE ended_ts IS NULL AND mode='auto'"):
            run = dict(r)
            if not run.get("job_id"):
                with self._lock:
                    if run["engine_id"] in self._submitting:
                        continue
                self._end(run["engine_id"], state="error", stage="error", reason="hub_restarted",
                          error={"code": "start_failed", "message": "hub 在提交作业时重启了，请重新启动"})
                report["ended"].append(run["engine_id"])
                continue
            if self.db.kv_get("pending_stop:" + run["job_id"]):
                continue
            if run["job_id"] in report["adopted"] or run["job_id"] in report["stopped"]:
                continue
            st = None
            try:
                st = self.runner.load_state(run["job_id"])
            except Exception:  # noqa: BLE001
                self._retry_reconcile_at = now + 60
                continue
            if st and _runner_reports_loss(st) and run["state"] != "stopping":
                self._vm_lost(run, release=bool(st.get("detached_monitor")))
                report["ended"].append(run["engine_id"])
            elif st is None or st.get("status") not in ACTIVE_STATUSES:
                self._end(run["engine_id"], state="off", stage="stopped", reason="reconciled")
                report["ended"].append(run["engine_id"])
        if any(report.values()):
            log.info("reconcile: %s", {k: len(v) for k, v in report.items()})
        self.publish_status()
        return report

    def _stop_job_quiet(self, job_id: str, why: str, eid: str | None = None) -> bool:
        """Persist intent before calling the runner, including for jobs without a DB row."""
        if not job_id or self.runner is None:
            return False
        key = "pending_stop:" + job_id
        with self._lock:
            if job_id in self._stopping_jobs:
                return False
            run = self.row(eid) if eid else None
            if run and run["runner_stop_ts"] is not None:
                return True
            pending = loads(self.db.kv_get(key), {})
            if pending.get("retry", 0) > self.clock():
                return False
            eid = pending.get("eid", eid)
            why = pending.get("why", why)
            self.db.kv_set(key, dumps({"eid": eid, "why": why, "retry": self.clock() + 60}))
            self._stopping_jobs.add(job_id)
        try:
            if eid and run and run["ended_ts"] is None:
                self._update(eid, state="stopping", message="正在确认 Colab 停机")
            result = self.runner.stop(job_id)
            mode = result.get("mode")
            job = result.get("job") or {}
            if mode != "fallback_stop" and not (
                mode == "graceful_cancel" and job.get("status") and job["status"] not in ACTIVE_STATUSES
                and not job.get("detached_monitor")  # stop_session failed despite a terminal process state
            ):
                log.warning("stop_job(%s) unconfirmed, will retry", job_id)
                return False
            if eid and why == "keepalive_failed":
                # SIGTERM may already have delivered stage=stopped during runner.stop().
                error = {"code": why, "message": "Colab 保活心跳异常，已停止作业。请检查保活进程和网络。"}
                self._end(eid, state="error", stage="error", reason=why, error=error)
                self._update(eid, state="error", stage="error", end_reason=why,
                             error_json=dumps(error), message=error["message"])
            elif eid:
                self._end(eid, state="off", stage="stopped", reason=why)
            with self.db.tx() as c:
                if eid:
                    c.execute("UPDATE engine_runs SET runner_stop_ts=? WHERE engine_id=?", (self.clock(), eid))
                c.execute("DELETE FROM kv WHERE key=?", (key,))
            return True
        except Exception as exc:
            log.warning("stop_job(%s) failed: %s", job_id, type(exc).__name__)
            return False
        finally:
            with self._lock:
                self._stopping_jobs.discard(job_id)
