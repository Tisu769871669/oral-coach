"""Targeted Drive outbox import (docs/protocol.md §8).

Never scans all ``runs/*``: only the outbox of runs that ended without ``hub_saved``, plus the
manual-notebook outbox ``MyDrive/oral-coach/outbox/``. Only bundles with ``DONE`` and without
``HUB_SAVED`` are imported; ``outbox_imports`` dedupes by (source, sha256 of session.json).
Uses rclone directly (no FUSE, so no 60 s directory cache).
"""

from __future__ import annotations

import json
import logging
import shutil
import tempfile
import threading
from collections import defaultdict
from pathlib import Path

from oral_hub import ingest
from oral_hub.config import Settings
from oral_hub.db import Database
from oral_hub.engine.events import Broadcaster
from oral_hub.rclone import Rclone, RcloneError
from oral_hub.util import ApiError, now_iso, sha256_hex

log = logging.getLogger("oral_hub.outbox")
RUN_OUTBOX_SUBPATH = "outputs/oral-coach/outbox"


class OutboxImporter:
    def __init__(self, settings: Settings, db: Database, rclone: Rclone, events: Broadcaster | None = None) -> None:
        self.s = settings
        self.db = db
        self.rclone = rclone
        self.events = events
        self._lock = threading.Lock()

    def scan_run(self, engine_id: str) -> dict[str, int]:
        run = self.db.one("SELECT drive_run_path FROM engine_runs WHERE engine_id=?", (engine_id,))
        if run is None or not run["drive_run_path"]:
            return {"imported": 0, "duplicate": 0, "failed": 0, "pending": 0}
        return self.scan(f"{run['drive_run_path'].rstrip('/')}/{RUN_OUTBOX_SUBPATH}", move_imported=False)

    def scan_manual(self) -> dict[str, int]:
        return self.scan(self.s.drive_manual_outbox, move_imported=True)

    def scan(self, base: str, *, move_imported: bool) -> dict[str, int]:
        report = {"imported": 0, "duplicate": 0, "failed": 0, "pending": 0}
        with self._lock:
            try:
                entries = self.rclone.lsjson(base, recursive=True, max_depth=3, files_only=True)
            except RcloneError as exc:
                log.warning("outbox list failed: %s", exc)
                report["failed"] += 1
                return report
            groups: dict[str, set[str]] = defaultdict(set)
            for e in entries:
                p = str(e.get("Path") or "")
                if "/" in p:
                    top, rest = p.split("/", 1)
                    groups[top].add(rest)
            for sid, files in sorted(groups.items()):
                if sid == "imported" or "HUB_SAVED" in files:
                    continue
                if "DONE" not in files or "session.json" not in files:
                    report["pending"] += 1
                    continue
                try:
                    status = self._import_bundle(f"{base.rstrip('/')}/{sid}", sid, move_imported)
                except Exception as exc:  # noqa: BLE001
                    log.warning("outbox import of %s failed: %s", sid, exc)
                    status = "failed"
                report[status] = report.get(status, 0) + 1
            self.db.kv_set("last_outbox_scan_at", now_iso())
        if report["imported"] and self.events is not None:
            self.events.publish({"type": "notice", "level": "info", "code": "outbox_imported",
                                 "message": f"从 Drive outbox 补导入了 {report['imported']} 次复盘", "engine_id": None})
        return report

    def _import_bundle(self, source: str, sid: str, move_imported: bool) -> str:
        self.s.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="outbox_", dir=str(self.s.tmp_dir)))
        try:
            self.rclone.copy(source, str(tmp / "b"))
            raw = (tmp / "b" / "session.json").read_bytes()
            digest = sha256_hex(raw)
            seen = self.db.one("SELECT status FROM outbox_imports WHERE source=? AND sha256=?", (source, digest))
            if seen is not None and seen["status"] in ("imported", "duplicate"):
                return "duplicate"
            try:
                body = json.loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("not an object")
                if body.get("session_id") is None:
                    body["session_id"] = sid
                review = body.get("review") if isinstance(body.get("review"), dict) else {}
                native = {s.get("native_audio") for s in review.get("sentences") or [] if isinstance(s, dict)}
                engine_id = body.get("engine_id") or review.get("engine_id")
                clips_dir = tmp / "b" / "clips"
                if clips_dir.is_dir():
                    for f in sorted(clips_dir.iterdir()):
                        if not f.is_file() or f.suffix.lower() not in (".m4a", ".mp4"):
                            continue
                        try:
                            ingest.store_blob(self.db, self.s.audio_dir, self.s.tz, engine_id=engine_id,
                                              session_id=body["session_id"], clip_id=f.stem,
                                              kind="native" if f.stem in native else "user", data=f.read_bytes(),
                                              sha256=None)
                        except ApiError as exc:
                            log.info("outbox clip %s skipped: %s", f.stem, exc.code)
                result = ingest.ingest_session(self.db, self.s.tz, engine_id, body, source="outbox",
                                               allow_missing_clips=True)
                status = "duplicate" if result.get("duplicate") else "imported"
                error = None
            except (ValueError, ApiError) as exc:
                status, error = "failed", str(getattr(exc, "message", exc))[:300]
            with self.db.tx() as c:
                c.execute(
                    "INSERT INTO outbox_imports(source, session_id, sha256, status, error, imported_at) VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(source, sha256) DO UPDATE SET status=excluded.status, error=excluded.error, "
                    "imported_at=excluded.imported_at",
                    (source, sid, digest, status, error, now_iso()),
                )
            if status != "failed" and move_imported:
                try:
                    base = source.rsplit("/", 1)[0]
                    self.rclone.move(source, f"{base}/imported/{sid}")
                except RcloneError as exc:  # best effort: the DB already dedupes
                    log.info("outbox move failed: %s", exc)
            return status
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
