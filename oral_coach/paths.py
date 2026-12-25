"""Storage and model weight cache path management (Google Drive + local fallback)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Mapping, MutableMapping

DEFAULT_DRIVE_MOUNT = Path("/content/drive")
DEFAULT_DRIVE_SUBDIR = Path("MyDrive/oral-coach")
DEFAULT_LOCAL_ROOT = Path("oral_coach_data")


@dataclass(frozen=True)
class StoragePaths:
    """Resolved directories for cached model weights and session Markdown reports."""

    root_dir: Path
    models_dir: Path
    hf_cache_dir: Path
    whisper_dir: Path
    kokoro_dir: Path
    sessions_dir: Path
    using_drive: bool

    def ensure_dirs(self) -> None:
        """Create all cache and session directories if they do not exist."""
        for directory in (
            self.root_dir,
            self.models_dir,
            self.hf_cache_dir,
            self.whisper_dir,
            self.kokoro_dir,
            self.sessions_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def session_report_path(
        self,
        *,
        timestamp: datetime | None = None,
        mode: str = "coach",
        suffix: str = ".md",
    ) -> Path:
        """Build a deterministic, filesystem-safe session report path."""
        ts = timestamp or datetime.now()
        safe_mode = "".join(ch for ch in mode.lower() if ch.isalnum() or ch in ("-", "_")) or "coach"
        stamp = ts.strftime("%Y-%m-%d_%H-%M-%S")
        ext = suffix if suffix.startswith(".") else f".{suffix}"
        return self.sessions_dir / f"{stamp}_{safe_mode}{ext}"


def is_colab_runtime() -> bool:
    """Return True when running inside Google Colab."""
    if "COLAB_RELEASE_TAG" in os.environ or "COLAB_GPU" in os.environ:
        return True
    try:
        import google.colab  # type: ignore[import-not-found]  # noqa: F401

        return True
    except ImportError:
        return False


def mount_google_drive(mount_point: str | Path = DEFAULT_DRIVE_MOUNT) -> bool:
    """Mount Google Drive if running inside Colab. Returns True if mounted/available."""
    mount_path = Path(mount_point)
    if (mount_path / "MyDrive").exists():
        return True
    try:
        from google.colab import drive  # type: ignore[import-not-found]

        drive.mount(str(mount_path), force_remount=False)
        return (mount_path / "MyDrive").exists()
    except Exception:
        return False


def resolve_storage_paths(
    *,
    root_override: str | Path | None = None,
    drive_mount: str | Path = DEFAULT_DRIVE_MOUNT,
    fallback_local: str | Path = DEFAULT_LOCAL_ROOT,
    create: bool = False,
) -> StoragePaths:
    """Resolve storage root, preferring Google Drive when mounted."""
    if root_override is not None:
        root = Path(root_override).expanduser()
        using_drive = str(root).startswith(str(Path(drive_mount)))
    else:
        mydrive = Path(drive_mount) / "MyDrive"
        if mydrive.exists():
            root = Path(drive_mount) / DEFAULT_DRIVE_SUBDIR
            using_drive = True
        else:
            root = Path(fallback_local).expanduser()
            using_drive = False

    models_dir = root / "models"
    paths = StoragePaths(
        root_dir=root,
        models_dir=models_dir,
        hf_cache_dir=models_dir / "hf_cache",
        whisper_dir=models_dir / "whisper",
        kokoro_dir=models_dir / "kokoro",
        sessions_dir=root / "sessions",
        using_drive=using_drive,
    )
    if create:
        paths.ensure_dirs()
    return paths


def is_on_google_drive(path: str | Path, drive_mount: str | Path = DEFAULT_DRIVE_MOUNT) -> bool:
    """True if ``path`` lives on the Google Drive FUSE mount (no +x bits, flaky symlinks)."""
    try:
        resolved = Path(path).expanduser().absolute()
    except Exception:
        return False
    mount = Path(drive_mount).absolute()
    return resolved == mount or mount in resolved.parents


def default_local_hf_home() -> Path:
    """Local (non-Drive) HF_HOME: ``/content/hf_home`` on Colab, else ``~/.cache/huggingface``."""
    if Path("/content").is_dir():
        return Path("/content/hf_home")
    return Path.home() / ".cache" / "huggingface"


def configure_cache_env(
    paths: StoragePaths,
    env: MutableMapping[str, str] | None = None,
    *,
    local_home: str | Path | None = None,
) -> dict[str, str]:
    """Point Hugging Face / Torch cache environment variables to persistent storage.

    Call this before importing heavy ML libraries so downloaded checkpoints land
    in Google Drive and are reused on subsequent Colab restarts.

    Only the *weight* caches go to Drive (``HF_HUB_CACHE``/``HUGGINGFACE_HUB_CACHE``,
    ``TORCH_HOME``; Whisper/Kokoro use their own Drive dirs). When the storage root is on
    Drive, ``HF_HOME`` and ``XDG_CACHE_HOME`` stay on local disk: Gradio downloads its
    ``frpc`` share-tunnel binary to ``$HF_HOME/gradio/frpc`` and Drive cannot keep the
    executable bit, which made ``share=True`` fail with ``PermissionError [Errno 13]``.
    """
    target_env = os.environ if env is None else env
    hub_cache = paths.hf_cache_dir / "hub"
    if paths.using_drive or is_on_google_drive(paths.root_dir):
        home = Path(local_home) if local_home is not None else default_local_hf_home()
        hf_home = home
        xdg_cache = home.parent / "xdg_cache" if home.name == "hf_home" else home / "xdg_cache"
    else:
        hf_home = paths.hf_cache_dir
        xdg_cache = paths.models_dir / "xdg_cache"
    updates = {
        "HF_HOME": str(hf_home),
        "HF_HUB_CACHE": str(hub_cache),
        "HUGGINGFACE_HUB_CACHE": str(hub_cache),
        "TORCH_HOME": str(paths.models_dir / "torch"),
        "XDG_CACHE_HOME": str(xdg_cache),
    }
    for key, value in updates.items():
        target_env[key] = value
    return updates


def read_hf_token(env: Mapping[str, str] | None = None) -> str | None:
    """Read HF_TOKEN safely from Colab Secrets or environment without ever logging it."""
    source_env = os.environ if env is None else env
    token = source_env.get("HF_TOKEN") or source_env.get("HUGGING_FACE_HUB_TOKEN")
    if token and token.strip():
        return token.strip()

    # Only probe Colab Secrets when using the live environment.
    if env is None:
        try:
            from google.colab import userdata  # type: ignore[import-not-found]

            secret = userdata.get("HF_TOKEN")
            if secret and secret.strip():
                return secret.strip()
        except Exception:
            return None
    return None
