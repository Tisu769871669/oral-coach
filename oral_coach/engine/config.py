"""Engine configuration from environment variables (stdlib only, no secrets in repr).

Three auth modes (docs/protocol.md §9):

* ``auto``   -- started by oral-hub through colab-autolab's ExperimentRunner. The hub
  generates two independent random tokens per start and injects them with
  ``ORAL_ENGINE_ID``: ``ORAL_SESSION_TOKEN`` (engine -> hub callbacks, Bearer) and
  ``ORAL_CLIENT_TOKEN`` (browser -> engine, Bearer). Both expire after 3 h.
* ``manual`` -- the owner runs the notebook by hand; ``ORAL_SHARED_SECRET`` comes from
  Colab Secrets (same value in oral-hub's EnvironmentFile). The secret never goes on the
  wire: callbacks are HMAC-signed (timestamp + nonce), and the browser token is derived
  ``HMAC(secret, "oral-coach/client/v1|<engine_id>")`` so the hub can compute it from the
  public ``engine_id`` (also for the "paste the gradio.live URL" fallback).
* ``dev``    -- ``ORAL_ENGINE_DEV=1``: no hub, ``http://localhost`` origins allowed;
  auth may be off, but only when the server is not shared publicly.

Env vars can also come from a ``KEY=VALUE`` file (``--env-file`` / ``ORAL_ENGINE_ENV_FILE``
/ ``$AUTOLAB_WORK_DIR/code/oral_engine.env``): ExperimentRunner persists the job's
``command`` string in its state JSON, so the hub must not put the token on the command
line. Explicit environment variables win over the file.
"""

from __future__ import annotations

import os
import re
import secrets
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Mapping, MutableMapping

from oral_coach.assess.gate import parse_mode as parse_assess_mode

DEFAULT_ALLOWED_ORIGINS = ("https://oral.example.com",)
DEFAULT_HUB_URL = "https://oral.example.com"
SESSION_TOKEN_TTL_S = 3 * 3600
IDLE_TIMEOUT_S = 15 * 60
IDLE_WARNING_S = 13 * 60
HARD_LIMIT_S = 2 * 3600  # confirmed by the owner; the page cannot extend it
HARD_WARNING_S = HARD_LIMIT_S - 2 * 60
HEARTBEAT_INTERVAL_S = 20.0  # hub marks the engine 'reconnecting' after 60 s without one
ENV_FILE_NAME = "oral_engine.env"
LONG_TERM_SECRET_KEYS = frozenset({"ORAL_SHARED_SECRET", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"})
STAGE_TIMEOUT_S = 25 * 60
SECRET_KEYS = ("ORAL_SESSION_TOKEN", "ORAL_CLIENT_TOKEN", "ORAL_SHARED_SECRET", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN")
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*$")
_ENGINE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")


class EngineConfigError(ValueError):
    """Bad / missing engine configuration (message never contains secret values)."""


def parse_env_file(text: str) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines (``#`` comments, optional quotes, optional ``export``)."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _ENV_LINE.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


def default_env_file(env: Mapping[str, str]) -> Path | None:
    explicit = env.get("ORAL_ENGINE_ENV_FILE")
    if explicit:
        return Path(explicit)
    work = env.get("AUTOLAB_WORK_DIR")
    if work:
        return Path(work) / "code" / ENV_FILE_NAME
    return None


def load_env_file(
    path: str | Path | None,
    env: MutableMapping[str, str],
    *,
    delete: bool = True,
) -> list[str]:
    """Merge a KEY=VALUE file into ``env`` (existing keys win); return the keys loaded.

    The file is deleted afterwards (best effort) so the token does not linger on the VM
    disk; the hub should also delete its Drive copy once the engine has registered.
    """
    if path is None:
        return []
    p = Path(path)
    if not p.is_file():
        return []
    values = parse_env_file(p.read_text(encoding="utf-8"))
    loaded = []
    for key, value in values.items():
        if key in LONG_TERM_SECRET_KEYS:
            # The env file travels through Drive: only this run's tokens belong there.
            print(f"[engine] warning: ignoring long-term secret {key} in the env file", flush=True)
            continue
        if key not in env or not env.get(key):
            env[key] = value
            loaded.append(key)
    if delete:
        try:
            p.unlink()
        except OSError:
            pass
    return loaded


def read_colab_secret(name: str) -> str | None:
    try:
        from google.colab import userdata  # type: ignore[import-not-found]

        value = userdata.get(name)
        return value.strip() if value and value.strip() else None
    except Exception:
        return None


def _float(env: Mapping[str, str], key: str, default: float | None) -> float | None:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise EngineConfigError(f"{key} 必须是数字") from exc


def _flag(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class EngineConfig:
    auth_mode: str  # "auto" | "manual" | "dev"
    engine_id: str
    hub_url: str | None
    allowed_origins: tuple[str, ...]
    started_at: float  # unix seconds; the 2 h hard limit counts from here
    expires_at: float | None
    share: bool = True
    auth_required: bool = True
    idle_timeout_s: float = IDLE_TIMEOUT_S
    idle_warning_s: float = IDLE_WARNING_S
    hard_limit_s: float = HARD_LIMIT_S
    hard_warning_s: float = HARD_WARNING_S
    heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S
    outbox_dir: Path | None = None
    data_root: str | None = None
    assess_mode: str = "auto"  # ORAL_ASSESS: auto (default) | on | off -- oral_coach.assess.gate
    stage_timeout_s: float = STAGE_TIMEOUT_S
    install_deps: bool = True
    character: str = "maple"
    llm_family: str = "qwen"
    duplex_backend: str = "moshi"
    moshi_voice: str = "female"
    duplex_precision: str = "auto"
    server_port: int | None = None
    _session_token: str | None = field(default=None, repr=False, compare=False)
    _client_token: str | None = field(default=None, repr=False, compare=False)
    _shared_secret: str | None = field(default=None, repr=False, compare=False)

    # ------------------------------------------------------------------ props
    @property
    def dev(self) -> bool:
        return self.auth_mode == "dev"

    @property
    def has_secret(self) -> bool:
        return bool(self._client_token or self._shared_secret)

    @property
    def deadline(self) -> float:
        return self.started_at + self.hard_limit_s

    def client_tokens(self) -> list[str]:
        """Bearer tokens the engine accepts from browsers (first one signs short SSE tokens)."""
        if self._client_token:
            return [self._client_token]
        if self._shared_secret:
            from oral_coach.engine.auth import derive_key

            return [derive_key(self._shared_secret, "client", self.engine_id)]
        return []

    def engine_token(self) -> str:
        tokens = self.client_tokens()
        if not tokens:
            raise EngineConfigError("没有配置客户端令牌或共享密钥")
        return tokens[0]

    def hub_auth(self) -> object | None:
        """Request signer for engine -> hub callbacks (Bearer or HMAC), ``None`` in dev."""
        from oral_coach.engine.auth import BearerAuth, HmacAuth

        if self._session_token:
            return BearerAuth(self._session_token)
        if self._shared_secret:
            return HmacAuth(self._shared_secret, self.engine_id)
        return None

    def secret_values(self) -> list[str]:
        return [v for v in (self._session_token, self._client_token, self._shared_secret) if v]

    def public_summary(self) -> dict[str, object]:
        """Safe to log / print: no secret material."""
        return {
            "auth_mode": self.auth_mode,
            "auth_required": self.auth_required,
            "engine_id": self.engine_id,
            "hub_url": self.hub_url or "",
            "allowed_origins": list(self.allowed_origins),
            "share": self.share,
            "idle_timeout_s": self.idle_timeout_s,
            "hard_limit_s": self.hard_limit_s,
            "deadline": round(self.deadline, 1),
            "expires_at": round(self.expires_at, 1) if self.expires_at else None,
            "secret": "configured" if self.has_secret else "missing",
            "assess": self.assess_mode,
        }

    def with_overrides(self, **changes: object) -> "EngineConfig":
        return replace(self, **changes)  # type: ignore[arg-type]

    # ------------------------------------------------------------------ build
    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        secret_reader: Callable[[str], str | None] | None = read_colab_secret,
        now: float | None = None,
    ) -> "EngineConfig":
        e = dict(os.environ if env is None else env)
        now = time.time() if now is None else now
        dev = _flag(e, "ORAL_ENGINE_DEV", False)
        share = _flag(e, "ORAL_SHARE", True)
        session_token = (e.get("ORAL_SESSION_TOKEN") or "").strip() or None
        client_token = (e.get("ORAL_CLIENT_TOKEN") or "").strip() or None
        shared = (e.get("ORAL_SHARED_SECRET") or "").strip() or None
        if not (session_token or client_token) and not shared and secret_reader is not None:
            shared = (secret_reader("ORAL_SHARED_SECRET") or "").strip() or None

        if session_token or client_token:
            if not (session_token and client_token):
                raise EngineConfigError("自动启动需要同时注入 ORAL_SESSION_TOKEN 和 ORAL_CLIENT_TOKEN")
            if session_token == client_token:
                raise EngineConfigError("ORAL_SESSION_TOKEN 和 ORAL_CLIENT_TOKEN 必须是两个不同的随机值")
            mode = "auto"
            shared = None
        elif shared:
            mode = "manual"
        elif dev:
            mode = "dev"
        else:
            raise EngineConfigError(
                "缺少访问凭据：由 oral-hub 启动时需要 ORAL_SESSION_TOKEN + ORAL_CLIENT_TOKEN；手动运行笔记本请在 "
                "Colab Secrets 里添加 ORAL_SHARED_SECRET（与 oral-hub 的 EnvironmentFile 相同）；只在本机调试可设 ORAL_ENGINE_DEV=1。"
            )
        for value in (session_token, client_token, shared):
            if value is not None and len(value) < 24:
                raise EngineConfigError("令牌/共享密钥太短（至少 24 个字符，建议 32 字节随机数）")

        engine_id = (e.get("ORAL_ENGINE_ID") or "").strip()
        if mode == "auto" and not engine_id:
            raise EngineConfigError("自动启动需要 ORAL_ENGINE_ID")
        if not engine_id:
            from oral_coach.ulid import new_ulid

            engine_id = new_ulid(int(now * 1000))
        if not _ENGINE_ID_RE.match(engine_id):
            raise EngineConfigError("ORAL_ENGINE_ID 只能包含字母、数字和 _ . : -（最长 80）")

        started_at = _float(e, "ORAL_STARTED_AT", None) or now
        if started_at > now + 60:
            started_at = now
        expires_at = _float(e, "ORAL_EXPIRES_AT", None)
        if mode in ("auto", "manual") and expires_at is None:
            expires_at = started_at + SESSION_TOKEN_TTL_S  # manual mode expires too (3 h)

        hub_raw = (e.get("ORAL_HUB_URL") or "").strip().rstrip("/")
        hub_off = hub_raw.lower() in ("none", "off", "0")
        hub_url = None if hub_off else (hub_raw or None)
        if hub_url is None and mode in ("auto", "manual") and not hub_off:
            hub_url = DEFAULT_HUB_URL
        if hub_url and not (hub_url.startswith("https://") or (dev and hub_url.startswith("http://"))):
            raise EngineConfigError("ORAL_HUB_URL 必须是 https:// 地址")

        origins_raw = e.get("ORAL_ALLOWED_ORIGINS")
        origins = tuple(o.strip().rstrip("/") for o in origins_raw.split(",") if o.strip()) if origins_raw else DEFAULT_ALLOWED_ORIGINS
        for origin in origins:
            if not (origin.startswith("https://") or (dev and origin.startswith("http://"))):
                raise EngineConfigError("ORAL_ALLOWED_ORIGINS 只能是 https:// 来源（开发模式可用 http://localhost）")

        # Limits: env may only make them *shorter* (tests / dev); never longer than 2 h.
        hard = min(_float(e, "ORAL_HARD_LIMIT_S", HARD_LIMIT_S) or HARD_LIMIT_S, HARD_LIMIT_S)
        idle = min(_float(e, "ORAL_IDLE_TIMEOUT_S", IDLE_TIMEOUT_S) or IDLE_TIMEOUT_S, IDLE_TIMEOUT_S)
        idle_warn = idle - (IDLE_TIMEOUT_S - IDLE_WARNING_S) if idle > (IDLE_TIMEOUT_S - IDLE_WARNING_S) else idle * 13 / 15
        hard_warn = hard - (HARD_LIMIT_S - HARD_WARNING_S) if hard > (HARD_LIMIT_S - HARD_WARNING_S) else hard * 0.9

        auth_required = True
        if mode == "dev" and not share:
            auth_required = _flag(e, "ORAL_DEV_REQUIRE_AUTH", False)
        if mode == "dev" and share:
            raise EngineConfigError("开发模式没有令牌时不能开 share 公网链接：请设 ORAL_SHARE=0，或配置 ORAL_SHARED_SECRET")

        outbox = e.get("ORAL_OUTBOX_DIR")
        port = e.get("ORAL_SERVER_PORT")
        return cls(
            auth_mode=mode,
            engine_id=engine_id,
            hub_url=None if (mode == "dev" and not e.get("ORAL_HUB_URL")) else hub_url,
            allowed_origins=origins + (("http://localhost", "http://127.0.0.1") if dev else ()),
            started_at=started_at,
            expires_at=expires_at,
            share=share,
            auth_required=auth_required,
            idle_timeout_s=idle,
            idle_warning_s=idle_warn,
            hard_limit_s=hard,
            hard_warning_s=hard_warn,
            heartbeat_interval_s=_float(e, "ORAL_HEARTBEAT_S", HEARTBEAT_INTERVAL_S) or HEARTBEAT_INTERVAL_S,
            outbox_dir=Path(outbox) if outbox else None,
            data_root=e.get("ORAL_DATA_ROOT") or None,
            assess_mode=parse_assess_mode(e.get("ORAL_ASSESS")),  # auto: only with a validated head
            stage_timeout_s=_float(e, "ORAL_STAGE_TIMEOUT_S", STAGE_TIMEOUT_S) or STAGE_TIMEOUT_S,
            install_deps=_flag(e, "ORAL_INSTALL_DEPS", True),
            character=e.get("ORAL_CHARACTER", "maple"),
            llm_family=e.get("ORAL_LLM_FAMILY", "qwen"),
            duplex_backend=e.get("ORAL_DUPLEX_BACKEND", "moshi"),
            moshi_voice=e.get("ORAL_MOSHI_VOICE", "female"),
            duplex_precision=e.get("ORAL_DUPLEX_PRECISION", "auto"),
            server_port=int(port) if port else None,
            _session_token=session_token,
            _client_token=client_token,
            _shared_secret=shared,
        )


def scrub(text: str, secrets_: list[str]) -> str:
    """Replace any secret value in ``text`` (for error messages / logs)."""
    out = text
    for s in secrets_:
        if s and len(s) >= 8:
            out = out.replace(s, "***")
    return out
