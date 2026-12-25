"""Thin rclone CLI wrapper (direct remote access, never the 60 s-cached FUSE mount)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any, Sequence


class RcloneError(RuntimeError):
    pass


@dataclass
class Rclone:
    bin: str = "rclone"
    timeout_s: float = 300.0

    def run(self, args: Sequence[str], *, timeout: float | None = None) -> str:
        cmd = [self.bin, *args]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout or self.timeout_s, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RcloneError(f"rclone {args[0] if args else ''}: {type(exc).__name__}") from None
        if proc.returncode != 0:
            tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
            raise RcloneError(f"rclone {args[0]} exit {proc.returncode}: {tail[0][:300]}")
        return proc.stdout

    # convenience -----------------------------------------------------------
    def deletefile(self, path: str, *, no_trash: bool = True) -> None:
        args = ["deletefile", path]
        if no_trash:
            args.append("--drive-use-trash=false")
        self.run(args, timeout=60)

    def delete_quiet(self, path: str) -> bool:
        """deletefile that treats "not found" as success."""
        try:
            self.deletefile(path)
            return True
        except RcloneError as exc:
            msg = str(exc).lower()
            return "not found" in msg or "doesn't exist" in msg or "directory not found" in msg

    def copyto(self, src: str, dst: str) -> None:
        self.run(["copyto", src, dst])

    def copy(self, src: str, dst: str, *extra: str) -> None:
        self.run(["copy", src, dst, *extra])

    def move(self, src: str, dst: str) -> None:
        self.run(["move", src, dst])

    def sync(self, src: str, dst: str, *extra: str) -> None:
        self.run(["sync", src, dst, *extra], timeout=1800)

    def lsjson(self, path: str, *, recursive: bool = False, max_depth: int | None = None,
               files_only: bool = False) -> list[dict[str, Any]]:
        args = ["lsjson", path]
        if recursive:
            args.append("-R")
        if max_depth is not None:
            args += ["--max-depth", str(max_depth)]
        if files_only:
            args.append("--files-only")
        try:
            out = self.run(args, timeout=120)
        except RcloneError as exc:
            if "directory not found" in str(exc).lower() or "not found" in str(exc).lower():
                return []
            raise
        try:
            data = json.loads(out or "[]")
        except ValueError:
            raise RcloneError("rclone lsjson: bad json") from None
        return data if isinstance(data, list) else []
