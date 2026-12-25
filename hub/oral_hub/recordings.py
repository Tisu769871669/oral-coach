"""Recordings: Range-capable serving, Drive archive, 90-day local retention, owner cleanup."""

from __future__ import annotations

import logging
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

from oral_hub.config import Settings
from oral_hub.db import Database
from oral_hub.rclone import Rclone, RcloneError
from oral_hub.util import iso, now_iso, utcnow

log = logging.getLogger("oral_hub.recordings")
OWNER_KINDS = ("user", "shadow")


class Recordings:
    def __init__(self, settings: Settings, db: Database, rclone: Rclone | None) -> None:
        self.s = settings
        self.db = db
        self.rclone = rclone
        self._lock = threading.Lock()

    def usage(self) -> dict[str, Any]:
        rows = self.db.all("SELECT kind, COUNT(*) n, COALESCE(SUM(size_bytes),0) b FROM audio_clips "
                           "WHERE deleted_at IS NULL GROUP BY kind")
        out: dict[str, Any] = {k: {"count": 0, "bytes": 0} for k in ("user", "shadow", "native")}
        for r in rows:
            out[r["kind"]] = {"count": r["n"], "bytes": r["b"]}
        out["local_days"] = self.s.recording_local_days
        out["drive_archived"] = self.db.scalar("SELECT COUNT(*) FROM audio_clips WHERE drive_synced_at IS NOT NULL "
                                               "AND deleted_at IS NULL", default=0)
        return out

    def local_file(self, session_id: str, clip_id: str) -> tuple[Path, str] | None:
        """Path to serve (fetching it back from Drive if it was evicted), or None."""
        row = self.db.one("SELECT * FROM audio_clips WHERE session_id=? AND clip_id=? AND deleted_at IS NULL",
                          (session_id, clip_id))
        if row is None:
            return None
        if row["local_path"]:
            p = self.s.audio_dir / row["local_path"]
            if p.is_file():
                return p, row["mime"]
        if row["drive_path"] and self.rclone is not None:
            name = Path(row["drive_path"]).name
            dst = self.s.audio_dir / session_id / name
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                self.rclone.copyto(row["drive_path"], str(dst))
            except RcloneError as exc:
                log.warning("fetch-back failed: %s", exc)
                return None
            with self.db.tx() as c:
                updated = c.execute("UPDATE audio_clips SET local_path=?, local_evicted_at=NULL "
                                    "WHERE session_id=? AND clip_id=? AND deleted_at IS NULL",
                                    (str(dst.relative_to(self.s.audio_dir)), session_id, clip_id))
                if not updated.rowcount:
                    dst.unlink(missing_ok=True)
                    return None
            return dst, row["mime"]
        return None

    # ----------------------------------------------------------------- cleanup
    def delete_owner_recordings(self, before: str | None = None) -> dict[str, Any]:
        """Delete the owner's own clips (user + shadow); keep native clips (SRS cards use them)."""
        sql = ("SELECT a.* FROM audio_clips a JOIN sessions s ON s.id=a.session_id WHERE a.deleted_at IS NULL "
               "AND a.kind IN ('user','shadow')")
        args: tuple[Any, ...] = ()
        if before:
            sql += " AND s.date_local < ?"
            args = (before,)
        count, size, pending = 0, 0, 0
        now_s = now_iso()
        with self.db.tx() as c:
            for r in c.execute(sql, args).fetchall():
                if r["local_path"]:
                    (self.s.audio_dir / r["local_path"]).unlink(missing_ok=True)
                c.execute("UPDATE audio_clips SET deleted_at=?, local_path=NULL WHERE session_id=? AND clip_id=?",
                          (now_s, r["session_id"], r["clip_id"]))
                if r["drive_path"]:
                    c.execute("INSERT OR IGNORE INTO drive_deletions(path, reason, created_at) VALUES (?,?,?)",
                              (r["drive_path"], "owner_cleanup", now_s))
                    pending += 1
                count += 1
                size += r["size_bytes"] or 0
        return {"ok": True, "deleted": {"count": count, "bytes": size}, "drive_pending": pending}

    def process_drive_deletions(self, limit: int = 500) -> int:
        if self.rclone is None:
            return 0
        rows = self.db.all("SELECT path FROM drive_deletions WHERE attempts < 20 ORDER BY created_at LIMIT ?", (limit,))
        if not rows:
            return 0
        root = self.s.drive_audio.rstrip("/") + "/"
        inside = [r["path"] for r in rows if r["path"].startswith(root)]
        others = [r["path"] for r in rows if not r["path"].startswith(root)]
        done: list[str] = []
        if inside:
            with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as fh:
                fh.write("\n".join(p[len(root):] for p in inside) + "\n")
                listing = fh.name
            try:
                self.rclone.run(["delete", self.s.drive_audio, "--files-from", listing, "--drive-use-trash=false"],
                                timeout=600)
                done += inside
            except RcloneError as exc:
                log.warning("batch drive delete failed: %s", exc)
            finally:
                Path(listing).unlink(missing_ok=True)
        for p in others:
            if self.rclone.delete_quiet(p):
                done.append(p)
        failed = [r["path"] for r in rows if r["path"] not in done]
        with self.db.tx() as c:
            for p in done:
                c.execute("DELETE FROM drive_deletions WHERE path=?", (p,))
            for p in failed:
                c.execute("UPDATE drive_deletions SET attempts=attempts+1 WHERE path=?", (p,))
        return len(done)

    # ----------------------------------------------------------------- archive
    def archive(self, max_sessions: int = 200) -> int:
        """Copy not-yet-archived clips to Drive ``oral-coach/hub-audio/<session_id>/``."""
        if self.rclone is None:
            return 0
        with self._lock:
            sids = [r["session_id"] for r in self.db.all(
                "SELECT DISTINCT session_id FROM audio_clips WHERE drive_synced_at IS NULL AND deleted_at IS NULL "
                "AND local_path IS NOT NULL LIMIT ?", (max_sessions,))]
            n = 0
            for sid in sids:
                local = self.s.audio_dir / sid
                if not local.is_dir():
                    continue
                dest = f"{self.s.drive_audio.rstrip('/')}/{sid}"
                batch = self.db.all("SELECT clip_id, local_path FROM audio_clips WHERE session_id=? AND "
                                    "drive_synced_at IS NULL AND deleted_at IS NULL AND local_path IS NOT NULL", (sid,))
                files = {r["clip_id"]: Path(r["local_path"]).name for r in batch
                         if (self.s.audio_dir / r["local_path"]).is_file()}
                if not files:
                    continue
                copied = False
                try:
                    with tempfile.NamedTemporaryFile("w", encoding="utf-8") as listing:
                        listing.write("\n".join(files.values()) + "\n")
                        listing.flush()
                        self.rclone.copy(str(local), dest, "--files-from", listing.name)
                    copied = True
                except RcloneError as exc:
                    log.warning("archive %s failed: %s", sid, exc)
                now_s = now_iso()
                with self.db.tx() as c:
                    for cid, name in files.items():
                        remote = f"{dest}/{name}"
                        # A concurrent cleanup may have missed this upload, even on partial failure.
                        row = c.execute("SELECT deleted_at FROM audio_clips WHERE session_id=? AND clip_id=?",
                                        (sid, cid)).fetchone()
                        if not row or row["deleted_at"]:
                            c.execute("INSERT OR IGNORE INTO drive_deletions(path, reason, created_at) VALUES (?,?,?)",
                                      (remote, "owner_cleanup", now_s))
                        elif copied and (local / name).is_file():
                            c.execute("UPDATE audio_clips SET drive_path=?, drive_synced_at=? WHERE session_id=? AND clip_id=?",
                                      (remote, now_s, sid, cid))
                            n += 1
            return n

    def evict_local(self) -> int:
        """Drop local copies older than the retention window once they are safely on Drive."""
        cutoff = iso(utcnow() - timedelta(days=self.s.recording_local_days))
        rows = self.db.all("SELECT session_id, clip_id, local_path FROM audio_clips WHERE deleted_at IS NULL AND "
                           "local_path IS NOT NULL AND drive_synced_at IS NOT NULL AND created_at < ?", (cutoff,))
        now_s = now_iso()
        with self.db.tx() as c:
            for r in rows:
                (self.s.audio_dir / r["local_path"]).unlink(missing_ok=True)
                c.execute("UPDATE audio_clips SET local_path=NULL, local_evicted_at=? WHERE session_id=? AND clip_id=?",
                          (now_s, r["session_id"], r["clip_id"]))
        return len(rows)
