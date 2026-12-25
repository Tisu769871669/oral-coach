"""Locate / download the Live2D files that must NOT live in the repository.

* **Live2D Cubism Core** (``live2dcubismcore.min.js``) is Live2D Inc. proprietary software.
  It is only fetched from Live2D's official host into the storage root (``<root>/vendor/``)
  when the user asks for it, and served from there, so the browser never talks to a third party.
* **Models** are bring-your-own: put yours in ``<root>/avatars/tide_live2d/`` with
  ``model.model3.json`` as the entry file. No model is shipped or downloaded.
* Optional **phone textures**: 2048 px copies in ``<model dir>/_mobile_2048/``.

Everything here is stdlib-only and never raises from :func:`prepare_live2d_assets`: missing
files just produce a report, and the page falls back to the voice-only card.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

Fetch = Callable[[str], bytes]

CUBISM_CORE_FILENAME = "live2dcubismcore.min.js"
# Official hosted Core URLs, as listed by https://cubism.live2d.com/sdk-web/js/download.js
# (the script behind https://www.live2d.com/en/sdk/download/web/):
#   core/05/  "Cubism 5.2" Core (reports 5.1.0, loads moc3 <= v5) - matches the Cubism 5
#             framework generation bundled in untitled-pixi-live2d-engine, so it is first;
#   cubismcore/  the legacy URL of the same file;
#   core/06/  Cubism 5.3 Core (moc3 v6). It renamed drawables.renderOrders ->
#             getRenderOrders(); js/stage_live2d.js shims that, so it is a working fallback.
CUBISM_CORE_URLS: tuple[str, ...] = (
    "https://cubism.live2d.com/sdk-web/core/05/live2dcubismcore.min.js",
    "https://cubism.live2d.com/sdk-web/cubismcore/live2dcubismcore.min.js",
    "https://cubism.live2d.com/sdk-web/core/06/live2dcubismcore.min.js",
)
CUBISM_CORE_ENV = "ORAL_COACH_CUBISM_CORE"
_CORE_MIN_BYTES = 50_000


TIDE_LIVE2D_DIRNAME = "tide_live2d"
MOBILE_TEXTURE_DIR = "_mobile_2048"
MOBILE_TEXTURE_SIZE = 2048

_USER_AGENT = "oral-coach-asset-fetcher/1.0"


@dataclass
class AssetStatus:
    """Outcome for one asset: ``cached`` | ``downloaded`` | ``failed`` | ``skipped``."""

    name: str
    action: str
    path: Path | None = None
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.action in ("cached", "downloaded")


@dataclass
class Live2DAssetsReport:
    core: AssetStatus
    models: list[AssetStatus] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.core.ok and all(m.ok or m.action == "skipped" for m in self.models)

    def summary_lines_zh(self) -> list[str]:
        labels = {"cached": "已缓存，跳过", "downloaded": "已下载", "failed": "失败", "skipped": "跳过"}
        lines = []
        for status in [self.core, *self.models]:
            icon = "✅" if status.ok else ("⏭️" if status.action == "skipped" else "⚠️")
            where = f" → {status.path}" if status.path and status.ok else ""
            extra = f"（{status.message}）" if status.message else ""
            lines.append(f"{icon} {status.name}: {labels.get(status.action, status.action)}{where}{extra}")
        if not self.ok:
            lines.append(
                "ℹ️ Live2D 资源不完整时，角色会改用纯语音卡片；语音对练不受影响。"
            )
        return lines


# --------------------------------------------------------------------- network


def http_get(url: str, *, timeout: float = 60.0, retries: int = 2, sleep: Callable[[float], None] = time.sleep) -> bytes:
    """GET ``url`` with a generic User-Agent and a couple of retries."""
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https URLs
                return resp.read()
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            last = exc
            if attempt < retries:
                sleep(1.5 * (attempt + 1))
    assert last is not None
    raise last


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# ------------------------------------------------------------- gzip sidecars

GZIP_SUFFIXES = (".moc3", ".json")  # PNG textures are already compressed
_gzip_lock = threading.Lock()


def gzip_sidecar(path: str | Path, cache_dir: str | Path, *, level: int = 6) -> Path:
    """Return a cached ``.gz`` copy of ``path`` (created once, refreshed when it changes).

    A large ``.moc3`` can be 16 MB and gzips to ~9.5 MB; through a gradio.live share link
    (~0.4 MB/s measured on Colab) that alone saves ~15 s on every cold page load.
    """
    import gzip
    import hashlib

    src = Path(path)
    st = src.stat()
    key = hashlib.sha1(f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:20]
    out = Path(cache_dir) / f"{key}{src.suffix}.gz"
    if out.is_file():
        return out
    with _gzip_lock:
        if out.is_file():
            return out
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".part")
        with src.open("rb") as fin, gzip.GzipFile(tmp, "wb", compresslevel=level, mtime=0) as fout:
            shutil.copyfileobj(fin, fout, 4 * 1024 * 1024)
        os.replace(tmp, out)
    return out


# ----------------------------------------------------------------- Cubism Core


def looks_like_cubism_core(data: bytes) -> bool:
    return len(data) >= _CORE_MIN_BYTES and b"Live2DCubismCore" in data[:8192]


def is_valid_cubism_core(path: str | Path) -> bool:
    try:
        p = Path(path)
        if not p.is_file() or p.stat().st_size < _CORE_MIN_BYTES:
            return False
        with p.open("rb") as handle:
            return b"Live2DCubismCore" in handle.read(8192)
    except OSError:
        return False


def cubism_core_cache_path(storage_root: str | Path) -> Path:
    return Path(storage_root) / "vendor" / CUBISM_CORE_FILENAME


def find_cubism_core(
    storage_root: str | Path | None,
    *,
    web_dir: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> Path | None:
    """Where the server can read the Core from: env override, Drive cache, local web/vendor."""
    environ = os.environ if env is None else env
    candidates: list[Path] = []
    if environ.get(CUBISM_CORE_ENV):
        candidates.append(Path(environ[CUBISM_CORE_ENV]).expanduser())
    if storage_root:
        candidates.append(cubism_core_cache_path(storage_root))
    if web_dir is None:
        from oral_coach.characters import WEB_DIR

        web_dir = WEB_DIR
    candidates.append(Path(web_dir) / "vendor" / CUBISM_CORE_FILENAME)
    for cand in candidates:
        if is_valid_cubism_core(cand):
            return cand
    return None


def ensure_cubism_core(
    dest: str | Path,
    *,
    fetch: Fetch | None = None,
    urls: Sequence[str] = CUBISM_CORE_URLS,
) -> AssetStatus:
    """Download the Core to ``dest`` (a file path) unless a valid copy is already there."""
    dest = Path(dest)
    name = "Live2D Cubism Core"
    if is_valid_cubism_core(dest):
        return AssetStatus(name, "cached", dest)
    fetch = fetch or http_get
    errors: list[str] = []
    for url in urls:
        try:
            data = fetch(url)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{url}: {exc}")
            continue
        if not looks_like_cubism_core(data):
            errors.append(f"{url}: 内容不像 live2dcubismcore.min.js")
            continue
        try:
            _atomic_write(dest, data)
        except OSError as exc:
            return AssetStatus(name, "failed", dest, f"写入失败：{exc}")
        return AssetStatus(name, "downloaded", dest, url)
    return AssetStatus(name, "failed", dest, "；".join(errors)[:600] or "没有可用的下载地址")


# --------------------------------------------------------------- Live2D model


def model_textures(model_json: str | Path) -> list[str]:
    """Texture paths (relative to the model dir) listed by a ``*.model3.json``."""
    data = json.loads(Path(model_json).read_text(encoding="utf-8-sig"))
    textures = data.get("FileReferences", {}).get("Textures", [])
    return [t for t in textures if isinstance(t, str) and t]


def mobile_textures_ready(model_json: str | Path, subdir: str = MOBILE_TEXTURE_DIR) -> bool:
    try:
        base = Path(model_json).parent
        textures = model_textures(model_json)
        return bool(textures) and all((base / subdir / t).is_file() for t in textures)
    except (OSError, ValueError, AttributeError):
        return False


def make_mobile_textures(
    model_json: str | Path,
    *,
    max_size: int = MOBILE_TEXTURE_SIZE,
    subdir: str = MOBILE_TEXTURE_DIR,
) -> AssetStatus:
    """Write downsampled copies of every texture to ``<model dir>/<subdir>/<same path>``.

    Live2D UVs are normalised, so a uniformly scaled atlas renders identically (just
    softer). Textures already <= ``max_size`` are copied unchanged. Needs Pillow.
    """
    name = f"手机版 {max_size} 贴图"
    model_json = Path(model_json)
    base = model_json.parent
    try:
        textures = model_textures(model_json)
    except (OSError, ValueError, AttributeError) as exc:
        return AssetStatus(name, "failed", None, f"读不了 model3.json：{exc}")
    if not textures:
        return AssetStatus(name, "failed", None, "model3.json 里没有贴图")
    out_root = base / subdir
    if mobile_textures_ready(model_json, subdir):
        return AssetStatus(name, "cached", out_root)
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return AssetStatus(name, "failed", out_root, "需要 Pillow（pip install pillow）")
    try:
        for rel in textures:
            src = base / rel
            dst = out_root / rel
            if dst.is_file():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(src) as img:
                img.load()
                w, h = img.size
                scale = min(1.0, max_size / float(max(w, h)))
                if scale < 1.0:
                    img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
                tmp = dst.with_name(dst.name + ".part")
                img.save(tmp, format="PNG", optimize=True)
            os.replace(tmp, dst)
    except Exception as exc:  # noqa: BLE001 - optional step, report and move on
        return AssetStatus(name, "failed", out_root, str(exc)[:300])
    return AssetStatus(name, "downloaded", out_root, "已生成")


def prepare_live2d_assets(
    storage_root: str | Path,
    *,
    fetch: Fetch | None = None,
    mobile_textures: bool = True,
) -> Live2DAssetsReport:
    """Notebook entry point: Core cached, phone textures for the user's own model. Never raises."""
    root = Path(storage_root)
    try:
        core = ensure_cubism_core(cubism_core_cache_path(root), fetch=fetch)
    except Exception as exc:  # noqa: BLE001 - must not break the notebook
        core = AssetStatus("Live2D Cubism Core", "failed", None, str(exc))
    name = "你自己的 Live2D 模型"
    found = sorted((root / "avatars" / TIDE_LIVE2D_DIRNAME).glob("*.model3.json"))
    if not found:
        return Live2DAssetsReport(core=core, models=[AssetStatus(name, "skipped", None, "没有放模型")])
    models = [AssetStatus(name, "cached", found[0].parent)]
    if mobile_textures:
        try:
            models.append(make_mobile_textures(found[0]))
        except Exception as exc:  # noqa: BLE001
            models.append(AssetStatus("手机版贴图", "failed", None, str(exc)))
    return Live2DAssetsReport(core=core, models=models)


__all__ = [
    "AssetStatus",
    "CUBISM_CORE_ENV",
    "CUBISM_CORE_FILENAME",
    "CUBISM_CORE_URLS",
    "TIDE_LIVE2D_DIRNAME",
    "MOBILE_TEXTURE_DIR",
    "Live2DAssetsReport",
    "cubism_core_cache_path",
    "ensure_cubism_core",
    "find_cubism_core",
    "gzip_sidecar",
    "http_get",
    "is_valid_cubism_core",
    "make_mobile_textures",
    "mobile_textures_ready",
    "model_textures",
    "prepare_live2d_assets",
]
