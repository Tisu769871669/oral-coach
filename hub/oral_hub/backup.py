"""Nightly backup: consistent ``.backup`` snapshot → ``integrity_check`` → gzip → rclone.

Keeps 14 daily and 4 weekly (Sunday, local time) copies both locally and on Drive
(``oral-coach/hub-backups/{daily,weekly}/``). ``ecdict.db`` is not backed up (rebuildable).

    python -m oral_hub.backup            # what the systemd timer runs
    python -m oral_hub.backup --no-upload
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from oral_hub.config import Settings
from oral_hub.rclone import Rclone, RcloneError
from oral_hub.util import now_iso, utcnow

log = logging.getLogger("oral_hub.backup")
KEEP_DAILY = 14
KEEP_WEEKLY = 4


class BackupError(RuntimeError):
    pass


def snapshot(db_path: Path, dest: Path) -> None:
    """Online-consistent copy via the SQLite backup API (safe while the hub is writing)."""
    src = sqlite3.connect(str(db_path), timeout=30)
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
        dst.commit()
        res = dst.execute("PRAGMA integrity_check").fetchall()
        if [r[0] for r in res] != ["ok"]:
            raise BackupError("integrity_check failed: " + "; ".join(str(r[0]) for r in res[:5]))
        dst.execute("PRAGMA journal_mode=DELETE")
    finally:
        dst.close()
        src.close()


def _gzip(src: Path, dest: Path) -> None:
    tmp = dest.with_name(dest.name + ".part")
    with open(src, "rb") as fi, gzip.open(tmp, "wb", compresslevel=6) as fo:
        shutil.copyfileobj(fi, fo, 1 << 20)
    os.replace(tmp, dest)


def _prune_local(folder: Path, keep: int) -> list[str]:
    files = sorted(folder.glob("oral_*.db.gz"))
    removed = []
    for f in files[:-keep] if len(files) > keep else []:
        f.unlink(missing_ok=True)
        removed.append(f.name)
    return removed


def _prune_remote(rc: Rclone, folder: str, keep: int) -> list[str]:
    names = sorted(e["Name"] for e in rc.lsjson(folder, files_only=True)
                   if str(e.get("Name", "")).startswith("oral_") and str(e.get("Name", "")).endswith(".db.gz"))
    removed = []
    for name in names[:-keep] if len(names) > keep else []:
        rc.deletefile(f"{folder}/{name}")
        removed.append(name)
    return removed


def run_backup(settings: Settings, *, rclone: Rclone | None = None, upload: bool = True,
               now: datetime | None = None) -> dict[str, Any]:
    now = now or utcnow()
    local_now = now.astimezone(settings.tz)
    if not settings.db_path.is_file():
        raise BackupError(f"数据库不存在：{settings.db_path}")
    daily_dir = settings.backup_dir / "daily"
    weekly_dir = settings.backup_dir / "weekly"
    for d in (daily_dir, weekly_dir):
        d.mkdir(parents=True, exist_ok=True)
    stamp = local_now.strftime("%Y%m%d")
    raw = settings.backup_dir / f".snapshot_{stamp}.db"
    raw.unlink(missing_ok=True)
    try:
        snapshot(settings.db_path, raw)
        daily = daily_dir / f"oral_{stamp}.db.gz"
        _gzip(raw, daily)
    finally:
        raw.unlink(missing_ok=True)
    report: dict[str, Any] = {"daily": str(daily), "weekly": None, "uploaded": [], "pruned": []}
    weekly = None
    if local_now.weekday() == 6:  # Sunday
        iso_year, iso_week, _ = local_now.isocalendar()
        weekly = weekly_dir / f"oral_{iso_year}W{iso_week:02d}.db.gz"
        shutil.copy2(daily, weekly)
        report["weekly"] = str(weekly)
    report["pruned"] += _prune_local(daily_dir, KEEP_DAILY) + _prune_local(weekly_dir, KEEP_WEEKLY)
    if upload:
        rc = rclone or Rclone(settings.rclone_bin)
        remote = settings.drive_backups.rstrip("/")
        rc.copyto(str(daily), f"{remote}/daily/{daily.name}")
        report["uploaded"].append(f"daily/{daily.name}")
        if weekly is not None:
            rc.copyto(str(weekly), f"{remote}/weekly/{weekly.name}")
            report["uploaded"].append(f"weekly/{weekly.name}")
        report["pruned"] += _prune_remote(rc, f"{remote}/daily", KEEP_DAILY)
        report["pruned"] += _prune_remote(rc, f"{remote}/weekly", KEEP_WEEKLY)
    try:
        conn = sqlite3.connect(str(settings.db_path), timeout=10)
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("INSERT INTO kv(key, value, updated_at) VALUES ('last_backup_at', ?, ?) ON CONFLICT(key) DO "
                     "UPDATE SET value=excluded.value, updated_at=excluded.updated_at", (now_iso(), now_iso()))
        conn.commit()
        conn.close()
    except sqlite3.Error as exc:
        log.warning("could not record last_backup_at: %s", exc)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m oral_hub.backup")
    ap.add_argument("--no-upload", action="store_true", help="只做本地备份，不上传 Drive")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        report = run_backup(Settings.from_env(), upload=not args.no_upload)
    except (BackupError, RcloneError, OSError, sqlite3.Error) as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
