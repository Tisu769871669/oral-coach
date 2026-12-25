"""PWA shell serving: precompressed .br/.gz chosen by Accept-Encoding, ETag from release.json, 304s."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import time
from pathlib import Path

import brotli
from fastapi.testclient import TestClient

CSS = b"body { color: red; }\n" * 200


def _dist(webapp: Path) -> str:
    """A small dist/ like `npm run dist` writes: files + sidecars + release.json."""
    (webapp / "css").mkdir()
    (webapp / "css" / "base.css").write_bytes(CSS)
    time.sleep(0.01)
    (webapp / "css" / "base.css.br").write_bytes(brotli.compress(CSS))
    (webapp / "css" / "base.css.gz").write_bytes(gzip.compress(CSS, mtime=0))
    (webapp / "icons").mkdir()
    (webapp / "icons" / "app-180.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 64)
    digest = hashlib.sha256(CSS).hexdigest()
    (webapp / "release.json").write_text(json.dumps(
        {"release": "abcdef123456", "files": {"css/base.css": {"sha256": digest, "bytes": len(CSS)}}}))
    return digest


def test_precompressed_by_accept_encoding(client: TestClient, settings) -> None:  # type: ignore[no-untyped-def]
    digest = _dist(settings.webapp_dir)
    r = client.get("/css/base.css", headers={"Accept-Encoding": "gzip, deflate, br"})
    assert r.status_code == 200 and r.headers["content-encoding"] == "br" and r.content == CSS  # client decodes
    assert r.headers["vary"] == "Accept-Encoding" and r.headers["content-type"].startswith("text/css")
    assert r.headers["etag"] == f'"{digest[:20]}-br"' and r.headers["cache-control"] == "no-cache"
    assert int(r.headers["content-length"]) == len(brotli.compress(CSS))  # the file as-is, not re-compressed
    r = client.get("/css/base.css", headers={"Accept-Encoding": "gzip"})
    assert r.headers["content-encoding"] == "gzip" and r.content == CSS and r.headers["etag"] == f'"{digest[:20]}-gz"'
    r = client.get("/css/base.css", headers={"Accept-Encoding": "br;q=0, identity"})
    assert "content-encoding" not in r.headers and r.content == CSS and r.headers["etag"] == f'"{digest[:20]}"'
    assert r.headers["vary"] == "Accept-Encoding"
    # binary formats: no sidecars, no Vary
    png = client.get("/icons/app-180.png", headers={"Accept-Encoding": "br"})
    assert png.status_code == 200 and "content-encoding" not in png.headers and "vary" not in png.headers
    # sidecars and release.json internals are not exposed as files of their own
    assert client.get("/css/base.css.br").status_code == 404
    assert client.get("/css/base.css.gz").status_code == 404


def test_etag_revalidation_and_stale_sidecar(client: TestClient, settings) -> None:  # type: ignore[no-untyped-def]
    _dist(settings.webapp_dir)
    r = client.get("/css/base.css", headers={"Accept-Encoding": "br"})
    again = client.get("/css/base.css", headers={"Accept-Encoding": "br", "If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and again.content == b"" and again.headers["etag"] == r.headers["etag"]
    assert again.headers["vary"] == "Accept-Encoding" and again.headers["cache-control"] == "no-cache"
    # a different encoding's tag does not match
    assert client.get("/css/base.css", headers={"Accept-Encoding": "gzip",
                                                "If-None-Match": r.headers["etag"]}).status_code == 200
    # someone edits the file by hand after the build: sidecars are older → served uncompressed,
    # and the release.json hash no longer applies (size differs) → mtime/size ETag
    css = settings.webapp_dir / "css" / "base.css"
    css.write_bytes(CSS + b"/* edit */")
    st = css.stat()
    os.utime(css, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    r = client.get("/css/base.css", headers={"Accept-Encoding": "br"})
    assert "content-encoding" not in r.headers and r.content.endswith(b"/* edit */")
    assert r.headers["etag"] != again.headers["etag"]


def test_shell_cache_headers(client: TestClient) -> None:
    assert client.get("/").headers["cache-control"] == "no-cache"
    assert client.get("/sw.js").headers["service-worker-allowed"] == "/"
    assert client.get("/app.3f9a1c2b.js").headers["cache-control"] == "public, max-age=31536000, immutable"
    r = client.get("/", headers={"Accept-Encoding": "br"})
    assert client.get("/", headers={"If-None-Match": r.headers["etag"]}).status_code == 304


def test_head_matches_get_and_preserves_asset_gate(client):
    for path in ("/", "/sw.js", "/app.3f9a1c2b.js", "/setup/account.js", "/password"):
        get = client.get(path)
        head = client.head(path)
        assert head.status_code == get.status_code == 200 and head.content == b""
        for name in ("etag", "content-length", "cache-control", "content-type", "content-encoding"):
            assert head.headers.get(name) == get.headers.get(name)
    assert client.head("/api/avatars/maple/manifest.json").status_code == 401
    assert client.head("/api/vendor/v1/live2dcubismcore.min.js").status_code == 401
    assert client.head("/api/unknown").status_code == 404
