"""oral-hub settings, read from ``ORAL_HUB_*`` environment variables (systemd EnvironmentFile).

Secrets (password hash, shared secret) are only ever read from the environment or from a
file named by ``*_FILE``; they are never logged (``Settings.__repr__`` hides them).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo

HUB_DIR = Path(__file__).resolve().parent.parent          # <repo>/hub
REPO_DIR = HUB_DIR.parent                                  # <repo>
# One DNS label: lowercase letters/digits, "-" allowed inside (not at either end); no dots, so no
# nested subdomains. Must stay identical to oral_coach/engine/hub_client.py and tools/engine_smoke.py
# (tests/test_url_regex.py checks this). Always applied with ``fullmatch``.
GRADIO_LABEL_RE = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
GRADIO_LIVE_RE = r"^https://" + GRADIO_LABEL_RE + r"\.gradio\.live/?$"
DEFAULT_CSP = (
    "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; media-src 'self' blob: data:; "
    "connect-src 'self' https://*.gradio.live wss://*.gradio.live; worker-src 'self' blob:; "
    "font-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
_SECRET_FIELDS = {"password_hash", "shared_secret"}


def _flag(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _secret(env: Mapping[str, str], key: str) -> str:
    """``KEY`` or the first line of the file named by ``KEY_FILE``."""
    value = (env.get(key) or "").strip()
    path = (env.get(key + "_FILE") or "").strip()
    if not value and path:
        try:
            value = Path(path).read_text(encoding="utf-8").strip().splitlines()[0].strip()
        except (OSError, IndexError):
            value = ""
    # EnvironmentFile values may be quoted
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value


@dataclass(frozen=True)
class Settings:
    public_origin: str = "https://oral.example.com"
    host: str = "127.0.0.1"
    port: int = 8795
    data_dir: Path = Path("/var/lib/oral-hub")
    backup_dir: Path = Path("/var/backups/oral-hub")
    webapp_dir: Path = REPO_DIR / "webapp" / "dist"   # `npm run dist` in webapp/ (DEPLOY.md)
    repo_dir: Path = REPO_DIR
    timezone: str = "Asia/Shanghai"
    password_hash: str = field(default="", repr=False)
    shared_secret: str = field(default="", repr=False)
    cookie_secure: bool = True
    require_sec_fetch: bool = True
    trusted_proxies: tuple[str, ...] = ("127.0.0.1", "::1")
    dev: bool = False
    csp: str = DEFAULT_CSP
    # engine control
    engine_auto: bool = True
    autolab_src: str = "/opt/colab-autolab/src"
    engine_url_re: str = GRADIO_LIVE_RE
    hard_limit_s: int = 7200
    token_ttl_s: int = 10800
    startup_timeout_s: int = 3600
    stop_grace_s: int = 240
    heartbeat_stale_s: int = 60
    heartbeat_dead_s: int = 180
    deadline_grace_s: int = 600
    # Drive / rclone
    rclone_bin: str = "rclone"
    rclone_remote: str = "gdrive:"
    drive_root: str = "oral-coach"
    recording_local_days: int = 90
    background: bool = True

    # ---- derived paths
    @property
    def db_path(self) -> Path:
        return self.data_dir / "oral.db"

    @property
    def ecdict_path(self) -> Path:
        return self.data_dir / "ecdict.db"

    @property
    def audio_dir(self) -> Path:
        return self.data_dir / "audio"

    @property
    def assets_dir(self) -> Path:
        return self.data_dir / "assets"

    @property
    def setup_code_path(self) -> Path:
        return self.data_dir / "setup_code.txt"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def cookie_name(self) -> str:
        return "__Host-oral_session" if self.cookie_secure else "oral_session"

    @property
    def allowed_origins(self) -> tuple[str, ...]:
        origins = [self.public_origin.rstrip("/")]
        if self.dev:
            origins += [f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"]
        return tuple(origins)

    def drive(self, *parts: str) -> str:
        """rclone path under the oral-coach Drive root, e.g. ``gdrive:oral-coach/outbox``."""
        rel = "/".join(p.strip("/") for p in (self.drive_root, *parts) if p and p.strip("/"))
        return f"{self.rclone_remote}{rel}"

    @property
    def drive_audio(self) -> str:
        return self.drive("hub-audio")

    @property
    def drive_manual_outbox(self) -> str:
        return self.drive("outbox")

    @property
    def drive_backups(self) -> str:
        return self.drive("hub-backups")

    @property
    def engine_url_pattern(self) -> re.Pattern[str]:
        return re.compile(self.engine_url_re if self.dev else GRADIO_LIVE_RE)

    def with_(self, **changes: object) -> "Settings":
        return replace(self, **changes)  # type: ignore[arg-type]

    def __repr__(self) -> str:  # never print secrets
        parts = []
        for f in fields(self):
            v = getattr(self, f.name)
            if f.name in _SECRET_FIELDS:
                v = "***" if v else ""
            parts.append(f"{f.name}={v!r}")
        return "Settings(" + ", ".join(parts) + ")"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        e = os.environ if env is None else env
        g = lambda k, d="": (e.get("ORAL_HUB_" + k) or d).strip()  # noqa: E731
        defaults = cls()
        data_dir = Path(g("DATA_DIR", str(defaults.data_dir)))
        dev = _flag(e, "ORAL_HUB_DEV", False)
        return cls(
            public_origin=g("PUBLIC_ORIGIN", defaults.public_origin).rstrip("/"),
            host=g("HOST", defaults.host),
            port=int(g("PORT", str(defaults.port))),
            data_dir=data_dir,
            backup_dir=Path(g("BACKUP_DIR", str(defaults.backup_dir))),
            webapp_dir=Path(g("WEBAPP_DIR", str(defaults.webapp_dir))),
            repo_dir=Path(g("REPO_DIR", str(defaults.repo_dir))),
            timezone=g("TIMEZONE", defaults.timezone),
            password_hash=_secret(e, "ORAL_HUB_PASSWORD_HASH"),
            shared_secret=_secret(e, "ORAL_HUB_SHARED_SECRET"),
            cookie_secure=_flag(e, "ORAL_HUB_COOKIE_SECURE", True),
            require_sec_fetch=_flag(e, "ORAL_HUB_REQUIRE_SEC_FETCH", True),
            trusted_proxies=tuple(x.strip() for x in g("TRUSTED_PROXIES", "127.0.0.1,::1").split(",") if x.strip()),
            dev=dev,
            csp=g("CSP", defaults.csp),
            engine_auto=_flag(e, "ORAL_HUB_ENGINE_AUTO", True),
            autolab_src=g("AUTOLAB_SRC", defaults.autolab_src),
            engine_url_re=g("DEV_ENGINE_URL_RE", GRADIO_LIVE_RE) if dev else GRADIO_LIVE_RE,
            rclone_bin=g("RCLONE_BIN", defaults.rclone_bin),
            rclone_remote=g("RCLONE_REMOTE", defaults.rclone_remote),
            drive_root=g("DRIVE_ROOT", defaults.drive_root),
            recording_local_days=int(g("RECORDING_LOCAL_DAYS", str(defaults.recording_local_days))),
            background=_flag(e, "ORAL_HUB_BACKGROUND", True),
        )

    def problems(self) -> list[str]:
        """Configuration problems worth refusing to start for (production)."""
        out = []
        if self.password_hash and not self.password_hash.startswith("$argon2id$"):
            out.append("ORAL_HUB_PASSWORD_HASH 不是 argon2id 哈希（用 hub/scripts/hash_password.py 生成，"
                       "或者留空、部署后在 /setup 页面设置）")
        if self.shared_secret and len(self.shared_secret) < 24:
            out.append("ORAL_HUB_SHARED_SECRET 至少 24 个字符")
        if not self.dev and not self.public_origin.startswith("https://"):
            out.append("ORAL_HUB_PUBLIC_ORIGIN 必须是 https")
        if not self.dev and not self.cookie_secure:
            out.append("生产环境不能关闭 ORAL_HUB_COOKIE_SECURE")
        return out
