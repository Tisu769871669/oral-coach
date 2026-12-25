"""Avatar assets: sync from Drive to local disk, prebuild versions, serve behind the login.

Layout under ``<data>/assets``::

    src/<character>/...                 rclone sync of the Drive folder (raw)
    src/_vendor/live2dcubismcore.min.js
    build/<character>/<version>/...     immutable build: files + .br/.gz sidecars + _mobile_2048/
    build/<character>/<version>/hub_manifest.json
    build/<character>/<version>/_thumb_128.webp   128 px square thumbnail for lists (catalog thumb_url)
    build/<character>/current.json      {"version": ..., "previous": ...}
    build/_vendor/<version>/live2dcubismcore.min.js (+ sidecars), build/_vendor/current.json

``version`` = first 12 hex of sha256 over (relative path, file sha256) of the source, so the
URL changes whenever the content changes and ``Cache-Control: immutable`` is safe.
Run ``python -m oral_hub.assets sync`` (nightly timer or by hand); the web process only reads.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import os
import shutil
import sys
import threading
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from oral_hub.catalog import Characters, avatar_source
from oral_hub.config import Settings
from oral_hub.rclone import Rclone, RcloneError

log = logging.getLogger("oral_hub.assets")

ALLOWED_SUFFIXES = {".json", ".moc3", ".png", ".webp", ".js", ".txt", ".md"}
COMPRESS_SUFFIXES = {".json", ".moc3", ".js", ".txt", ".md"}
MEDIA_TYPES = {".json": "application/json", ".moc3": "application/octet-stream", ".png": "image/png",
               ".webp": "image/webp", ".js": "text/javascript; charset=utf-8", ".txt": "text/plain; charset=utf-8",
               ".md": "text/plain; charset=utf-8"}
MOBILE_DIR = "_mobile_2048"
MOBILE_SIZE = 2048
VENDOR = "_vendor"
CORE_NAME = "live2dcubismcore.min.js"
MANIFEST_NAME = "hub_manifest.json"
THUMB_SIZE = 128
THUMB_NAME = f"_thumb_{THUMB_SIZE}.webp"     # derived, lives next to the build (same version in the URL)
THUMB_SOURCES = ("thumb.webp", "thumb.png")  # optional hand-made square icon in the Drive folder (any renderer)


# ============================================================================ build
def _sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _source_files(src: Path) -> list[str]:
    out = []
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src).as_posix()
        if any(part.startswith(".") for part in rel.split("/")) or rel.startswith(MOBILE_DIR + "/"):
            continue
        if p.suffix.lower() in ALLOWED_SUFFIXES:
            out.append(rel)
    return out


def content_version(src: Path, files: list[str]) -> str:
    h = hashlib.sha256()
    for rel in files:
        h.update(rel.encode("utf-8") + b"\0" + _sha_file(src / rel).encode("ascii") + b"\n")
    return h.hexdigest()[:12]


def _write_sidecars(path: Path) -> list[str]:
    data = path.read_bytes()
    encs = []
    try:
        import brotli  # type: ignore[import-not-found]

        path.with_name(path.name + ".br").write_bytes(brotli.compress(data, quality=11))
        encs.append("br")
    except ImportError:
        pass
    with gzip.GzipFile(path.with_name(path.name + ".gz"), "wb", compresslevel=9, mtime=0) as fh:
        fh.write(data)
    encs.append("gzip")
    return encs


def _make_mobile_textures(build: Path, model_json: Path, prebuilt: Path | None = None) -> int:
    """2048² copies of every texture under ``_mobile_2048/`` (reuse Drive's copies when complete)."""
    data = json.loads(model_json.read_text(encoding="utf-8-sig"))
    textures = [t for t in (data.get("FileReferences", {}).get("Textures") or []) if isinstance(t, str)]
    total = 0
    if prebuilt is not None and textures and all((prebuilt / t).is_file() for t in textures):
        for rel in textures:
            dst = build / MOBILE_DIR / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(prebuilt / rel, dst)
            total += dst.stat().st_size
        return total
    from PIL import Image  # type: ignore[import-not-found]

    for rel in textures:
        src = build / rel
        dst = build / MOBILE_DIR / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as img:
            img.load()
            w, h = img.size
            scale = min(1.0, MOBILE_SIZE / float(max(w, h)))
            if scale < 1.0:
                img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
            img.save(dst, format="PNG", optimize=True)
        total += dst.stat().st_size
    return total


def _rewrite_urls(value: Any, files: set[str], base_url: str) -> Any:
    if isinstance(value, dict):
        return {k: _rewrite_urls(v, files, base_url) for k, v in value.items()}
    if isinstance(value, list):
        return [_rewrite_urls(v, files, base_url) for v in value]
    if isinstance(value, str) and value in files:
        return base_url + quote(value)
    return value


def _sprite_manifest(build: Path, files: set[str], base_url: str) -> dict[str, Any]:
    raw = json.loads((build / "manifest.json").read_text(encoding="utf-8"))
    exprs = raw.get("expressions")
    if isinstance(exprs, dict):  # normalise "happy": "file.webp" -> {"image": ...} like v3 public_manifest
        raw["expressions"] = {k: ({"image": v} if isinstance(v, str) else v) for k, v in exprs.items()}
    return _rewrite_urls(raw, files - {"manifest.json"}, base_url)


def _face_square(raw: dict[str, Any], size: tuple[int, int]) -> tuple[int, int, int, int]:
    """Square crop around the sprite's ``face_box`` (with hair and shoulders), else the top centre."""
    w, h = size
    box = raw.get("face_box") if isinstance(raw.get("face_box"), dict) else None
    try:
        fx, fy, fw, fh = (float(box[k]) for k in ("x", "y", "width", "height"))  # type: ignore[index]
        side = max(fw, fh) * 1.9
        cx, cy = fx + fw / 2, fy + fh / 2 + fh * 0.1
    except (TypeError, KeyError, ValueError):
        side = min(w, h) * 0.6
        cx, cy = w / 2, side / 2
    side = max(1.0, min(side, w, h))
    left = min(max(0.0, cx - side / 2), w - side)
    top = min(max(0.0, cy - side / 2), h - side)
    return round(left), round(top), round(left + side), round(top + side)


def make_thumbnail(build: Path, renderer: str) -> bool:
    """Write ``build/_thumb_128.webp``. Source: ``thumb.(webp|png)`` if present, else the sprite's base
    image cropped around ``face_box``. Live2D packs without a ``thumb.*`` get none (the PWA shows the
    theme glyph). Never fails the build."""
    dst = build / THUMB_NAME
    if dst.is_file():
        return True
    try:
        from PIL import Image  # type: ignore[import-not-found]

        src = next((build / n for n in THUMB_SOURCES if (build / n).is_file()), None)
        raw: dict[str, Any] = {}
        if src is None and renderer != "live2d" and (build / "manifest.json").is_file():
            raw = json.loads((build / "manifest.json").read_text(encoding="utf-8"))
            base = raw.get("base")
            if isinstance(base, str) and PurePosixPath(base).suffix.lower() in {".png", ".webp"}:
                cand = (build / base).resolve()
                if build.resolve() in cand.parents and cand.is_file():
                    src = cand
        if src is None:
            return False
        with Image.open(src) as img:
            img.load()
            img = img.convert("RGBA")
            if src.name not in THUMB_SOURCES:
                img = img.crop(_face_square(raw, img.size))
            side = min(img.size)
            if img.size[0] != img.size[1]:  # centre-crop a hand-made thumb to a square
                l, t = (img.size[0] - side) // 2, (img.size[1] - side) // 2
                img = img.crop((l, t, l + side, t + side))
            img = img.resize((THUMB_SIZE, THUMB_SIZE), Image.LANCZOS)
            tmp = dst.with_name(dst.name + ".tmp")
            img.save(tmp, format="WEBP", quality=82, method=6)
            os.replace(tmp, dst)
        return True
    except Exception as exc:  # noqa: BLE001 - a thumbnail is optional
        log.warning("thumbnail for %s failed: %s", build, exc)
        return False


def build_character(settings: Settings, char: dict[str, Any], *, keep_versions: int = 2) -> dict[str, Any]:
    cid = char["id"]
    src = settings.assets_dir / "src" / cid
    if not src.is_dir():
        return {"character": cid, "status": "missing", "reason": "本地没有素材（先 sync）"}
    files = _source_files(src)
    renderer = char.get("renderer") or "sprite2d"
    if renderer == "live2d":
        model_file = (char.get("live2d") or {}).get("model_file") or ""
        if model_file not in files:
            return {"character": cid, "status": "invalid", "reason": f"缺少 {model_file}"}
    elif "manifest.json" not in files:
        return {"character": cid, "status": "invalid", "reason": "缺少 manifest.json"}
    version = content_version(src, files)
    root = settings.assets_dir / "build" / cid
    final = root / version
    if not (final / MANIFEST_NAME).is_file():
        tmp = root / (version + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        base_url = f"/api/avatars/{cid}/{version}/"
        entries = []
        for rel in files:
            dst = tmp / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / rel, dst)
            enc = _write_sidecars(dst) if dst.suffix.lower() in COMPRESS_SUFFIXES else []
            entries.append({"path": rel, "url": base_url + quote(rel), "bytes": dst.stat().st_size, "encodings": enc})
        manifest: dict[str, Any] = {"character": cid, "renderer": renderer, "version": version, "base_url": base_url,
                                    "total_bytes": sum(e["bytes"] for e in entries), "files": entries}
        if renderer == "live2d":
            live = dict(char.get("live2d") or {})
            live.pop("model_dir", None)
            mobile_bytes = None
            try:
                mobile_total = _make_mobile_textures(tmp, tmp / live["model_file"], src / MOBILE_DIR)
                tex = json.loads((tmp / live["model_file"]).read_text(encoding="utf-8-sig")) \
                    .get("FileReferences", {}).get("Textures") or []
                full_tex = sum((tmp / t).stat().st_size for t in tex)
                mobile_bytes = manifest["total_bytes"] - full_tex + mobile_total
                live["mobile_textures"] = MOBILE_DIR
            except Exception as exc:  # noqa: BLE001 - phone textures are optional
                log.warning("mobile textures for %s failed: %s", cid, exc)
                live["mobile_textures"] = ""
            live["model_url"] = base_url + quote(live["model_file"])
            manifest["live2d"] = live
            manifest["mobile_bytes"] = mobile_bytes
            manifest["credit"] = live.get("credit") or ""
        else:
            sprite = _sprite_manifest(tmp, set(files), base_url)
            manifest["sprite2d"] = sprite
            attr = sprite.get("attribution") if isinstance(sprite.get("attribution"), dict) else {}
            bits = [f"立绘：{attr['artist']}" if attr.get("artist") else "",
                    f"原设计：{attr['original_design']}" if attr.get("original_design") else "",
                    str(attr.get("license") or "")]
            manifest["credit"] = " · ".join(b for b in bits if b)
        (tmp / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        shutil.rmtree(final, ignore_errors=True)
        os.replace(tmp, final)
    # Also for builds made before thumbnails existed (2016566): same version, the file is just added.
    thumb = make_thumbnail(final, renderer)
    _set_current(root, version, keep_versions)
    return {"character": cid, "status": "ok", "version": version, "thumb": thumb}


def _set_current(root: Path, version: str, keep_versions: int) -> None:
    cur_file = root / "current.json"
    try:
        cur = json.loads(cur_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cur = {}
    if cur.get("version") != version:
        cur = {"version": version, "previous": cur.get("version")}
        tmp = cur_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur), encoding="utf-8")
        os.replace(tmp, cur_file)
    keep = {cur.get("version"), cur.get("previous")} if keep_versions > 1 else {cur.get("version")}
    for d in root.iterdir():
        if d.is_dir() and d.name not in keep:
            shutil.rmtree(d, ignore_errors=True)


def build_vendor(settings: Settings) -> dict[str, Any]:
    src = settings.assets_dir / "src" / VENDOR / CORE_NAME
    if not src.is_file() or src.stat().st_size < 50_000:
        return {"character": VENDOR, "status": "missing"}
    version = _sha_file(src)[:12]
    root = settings.assets_dir / "build" / VENDOR
    final = root / version
    if not (final / CORE_NAME).is_file():
        tmp = root / (version + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        shutil.copy2(src, tmp / CORE_NAME)
        _write_sidecars(tmp / CORE_NAME)
        os.replace(tmp, final)
    _set_current(root, version, 2)
    return {"character": VENDOR, "status": "ok", "version": version}


def sync(settings: Settings, *, fetch: bool = True, rclone: Rclone | None = None) -> list[dict[str, Any]]:
    rc = rclone or Rclone(settings.rclone_bin)
    chars = Characters(settings.repo_dir).all()
    out = []
    for char in chars:
        rel = avatar_source(char)
        if not rel:
            continue
        if fetch:
            try:
                rc.sync(settings.drive(rel), str(settings.assets_dir / "src" / char["id"]))
            except RcloneError as exc:
                out.append({"character": char["id"], "status": "fetch_failed", "reason": str(exc)})
                continue
        out.append(build_character(settings, char))
    if fetch:
        try:
            rc.copyto(settings.drive("vendor", CORE_NAME), str(settings.assets_dir / "src" / VENDOR / CORE_NAME))
        except RcloneError as exc:
            out.append({"character": VENDOR, "status": "fetch_failed", "reason": str(exc)})
    out.append(build_vendor(settings))
    return out


# ============================================================================ serve
class AvatarStore:
    def __init__(self, settings: Settings) -> None:
        self.root = settings.assets_dir / "build"
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def _current(self, cid: str) -> dict[str, Any] | None:
        f = self.root / cid / "current.json"
        try:
            mtime = f.stat().st_mtime
        except OSError:
            return None
        with self._lock:
            hit = self._cache.get(cid)
            if hit and hit[0] == mtime:
                return hit[1]
        try:
            cur = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        with self._lock:
            self._cache[cid] = (mtime, cur)
        return cur

    def version(self, cid: str) -> str | None:
        cur = self._current(cid)
        return cur.get("version") if cur else None

    def manifest(self, cid: str) -> dict[str, Any] | None:
        ver = self.version(cid)
        if not ver:
            return None
        try:
            return json.loads((self.root / cid / ver / MANIFEST_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def thumb_url(self, cid: str) -> str | None:
        ver = self.version(cid)
        if not ver or not (self.root / cid / ver / THUMB_NAME).is_file():
            return None
        return f"/api/avatars/{cid}/{ver}/{THUMB_NAME}"

    def avatar_info(self, cid: str) -> dict[str, Any]:
        ver = self.version(cid)
        return {"available": bool(ver), "version": ver,
                "manifest_url": f"/api/avatars/{cid}/manifest.json" if ver else None,
                "thumb_url": self.thumb_url(cid)}

    def vendor_url(self) -> str | None:
        ver = self.version(VENDOR)
        return f"/api/vendor/{ver}/{CORE_NAME}" if ver else None

    def resolve(self, cid: str, version: str, rel: str, accept_encoding: str = "") -> tuple[Path, str, str | None] | None:
        """``(file, media_type, content_encoding)`` or ``None`` (unknown / not allowed)."""
        cur = self._current(cid)
        if not cur or version not in (cur.get("version"), cur.get("previous")) or not version:
            return None
        pure = PurePosixPath(rel)
        if (not rel or rel.startswith("/") or "\\" in rel or any(p in ("..", ".", "") or p.startswith(".") for p in pure.parts)
                or pure.suffix.lower() not in ALLOWED_SUFFIXES or pure.name == MANIFEST_NAME):
            return None
        base = (self.root / cid / version).resolve()
        path = (base / rel).resolve()
        if base not in path.parents or not path.is_file():
            return None
        media = MEDIA_TYPES.get(pure.suffix.lower(), "application/octet-stream")
        accepted = {x.split(";")[0].strip().lower() for x in accept_encoding.split(",")}
        for enc, ext in (("br", ".br"), ("gzip", ".gz")):
            side = path.with_name(path.name + ext)
            if enc in accepted and side.is_file():
                return side, media, enc
        return path, media, None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m oral_hub.assets", description="同步并预处理形象素材")
    ap.add_argument("command", choices=["sync", "build"], help="sync = 从 Drive 拉取后构建；build = 只用本地 src 构建")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = Settings.from_env()
    report = sync(settings, fetch=args.command == "sync")
    for item in report:
        print(json.dumps(item, ensure_ascii=False))
    return 0 if all(r.get("status") == "ok" for r in report) else 1


if __name__ == "__main__":
    sys.exit(main())
