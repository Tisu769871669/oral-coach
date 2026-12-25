"""``python -m oral_hub``: one uvicorn worker on 127.0.0.1 (cloudflared forwards to it)."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import uvicorn

from oral_hub.app import create_app
from oral_hub.config import Settings


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    problems = settings.problems()
    if problems and not settings.dev:
        for p in problems:
            print(f"配置错误：{p}", file=sys.stderr)
        return 2
    pid_file = os.environ.get("ORAL_HUB_PID_FILE")
    if pid_file:
        Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")
    try:
        uvicorn.run(create_app(settings), host=settings.host, port=settings.port, workers=1,
                    proxy_headers=False, server_header=False, log_level="info", timeout_graceful_shutdown=5)
    finally:
        if pid_file:
            Path(pid_file).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
