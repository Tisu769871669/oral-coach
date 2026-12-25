"""The PWA shell (public): files from ``ORAL_HUB_WEBAPP_DIR`` (= ``webapp/dist`` built by ``npm run dist``).

* Precompressed: ``npm run dist`` writes ``<file>.br`` / ``<file>.gz`` next to every text file; the hub
  sends one of them as-is when the browser accepts it (``Content-Encoding``, ``Vary: Accept-Encoding``)
  and never compresses on the fly.
* Versioned caching: ``dist/release.json`` holds the release (``sw.js`` RELEASE) and a content hash
  per file. ETag = that hash (+ encoding), ``Cache-Control: no-cache`` → a revalidation costs one 304
  and a new release is picked up at once; the service worker keeps its own ``oc-shell-<release>``
  copy. File names with a content hash (``*.<hex8+>.ext``) are ``immutable``.
* Without ``release.json`` (hand-made dir, tests) the ETag falls back to mtime + size.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi.responses import FileResponse, Response

log = logging.getLogger("oral_hub.webapp")

RELEASE_FILE = "release.json"
HASHED_RE = re.compile(r"\.[0-9a-f]{8,}\.[A-Za-z0-9]+$")
NO_CACHE_FILES = {"index.html", "sw.js", "manifest.webmanifest", RELEASE_FILE}
COMPRESSIBLE = {".html", ".js", ".mjs", ".css", ".svg", ".json", ".webmanifest", ".txt", ".map"}
SIDECARS = ((".br", "br"), (".gz", "gzip"))
MEDIA = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml", ".json": "application/json", ".webmanifest": "application/manifest+json",
    ".txt": "text/plain; charset=utf-8", ".map": "application/json", ".png": "image/png",
    ".webp": "image/webp", ".ico": "image/x-icon", ".woff2": "font/woff2", ".wasm": "application/wasm",
}


def _accepts(accept_encoding: str) -> set[str]:
    out = set()
    for part in (accept_encoding or "").lower().split(","):
        name, _, params = part.strip().partition(";")
        q = params.strip()
        if q.startswith("q=") and q[2:].strip() in ("0", "0.0", "0.00", "0.000"):
            continue
        if name:
            out.add(name.strip())
    return out


class WebappFiles:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        self._release: tuple[float, dict[str, Any]] | None = None

    # ------------------------------------------------------------------ lookup
    def release(self) -> dict[str, Any]:
        f = self.root / RELEASE_FILE
        try:
            mtime = f.stat().st_mtime
        except OSError:
            return {}
        with self._lock:
            if self._release and self._release[0] == mtime:
                return self._release[1]
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            data = {}
        with self._lock:
            self._release = (mtime, data)
        return data

    def file(self, path: str) -> Path | None:
        """The file for a URL path (``""`` → index.html), or ``None``. Never leaves the root and never
        exposes the ``.br`` / ``.gz`` sidecars or dot files directly."""
        if "\\" in path or "\x00" in path:
            return None
        rel = PurePosixPath(path or "index.html")
        if rel.is_absolute() or any(p in ("..", ".") or p.startswith(".") for p in rel.parts):
            return None
        if rel.suffix in (".br", ".gz"):
            return None
        root = self.root.resolve()
        target = (root / str(rel)).resolve()
        if target.is_dir():
            target = target / "index.html"
        if root not in target.parents or not target.is_file():
            return None
        return target

    @property
    def has_index(self) -> bool:
        return (self.root / "index.html").is_file()

    # ---------------------------------------------------------------- response
    def response(self, target: Path, request_headers: Any, *, cache: str | None = None) -> Response:
        name = target.name
        suffix = target.suffix.lower()
        if cache is None:
            if name in NO_CACHE_FILES:
                cache = "no-cache"
            elif HASHED_RE.search(name):
                cache = "public, max-age=31536000, immutable"
            else:
                cache = "no-cache"  # revalidate by ETag (content hash): cheap 304, never stale
        headers = {"Cache-Control": cache}
        send, encoding = target, None
        if suffix in COMPRESSIBLE:
            headers["Vary"] = "Accept-Encoding"
            accepted = _accepts(request_headers.get("accept-encoding", ""))
            st = target.stat()
            for ext, enc in SIDECARS:
                side = target.with_name(name + ext)
                if enc in accepted and side.is_file() and side.stat().st_mtime_ns >= st.st_mtime_ns:
                    send, encoding = side, enc
                    break
        etag = self._etag(target, encoding)
        headers["ETag"] = etag
        if name == "sw.js":
            headers["Service-Worker-Allowed"] = "/"
        inm = request_headers.get("if-none-match")
        if inm and etag in [t.strip().removeprefix("W/") for t in inm.split(",")]:
            return Response(status_code=304, headers=headers)
        if encoding:
            headers["Content-Encoding"] = encoding
        return FileResponse(send, media_type=MEDIA.get(suffix), headers=headers)

    def _etag(self, target: Path, encoding: str | None) -> str:
        rel = target.relative_to(self.root.resolve()).as_posix()
        files = self.release().get("files")
        entry = files.get(rel) if isinstance(files, dict) else None
        digest = entry.get("sha256") if isinstance(entry, dict) else None
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{8,64}", digest):
            # only trust the manifest while the file is the one it describes
            if entry.get("bytes") in (None, target.stat().st_size):
                base = digest[:20]
            else:
                base = None
        else:
            base = None
        if base is None:
            st = target.stat()
            base = f"{st.st_mtime_ns:x}-{st.st_size:x}"
        suffix = {"br": "-br", "gzip": "-gz"}.get(encoding or "", "")
        return f'"{base}{suffix}"'
