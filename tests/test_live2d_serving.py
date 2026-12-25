"""Live2D files are served gzipped, 2048 px textures are the default, mobile top bar and card tag fit."""

from __future__ import annotations

import gzip
import os
import re
import time
from pathlib import Path

import pytest

from oral_coach import live2d_assets as la
from tests.test_avatar_app import _controller
from tests.test_live2d import CORE_BYTES, _write_model

WEB = Path(__file__).resolve().parent.parent / "oral_coach" / "web"


def test_gzip_sidecar_is_cached_and_refreshed(tmp_path: Path) -> None:
    src = tmp_path / "m.moc3"
    src.write_bytes(b"MOC3" + b"\x01\x02" * 50_000)
    cache = tmp_path / "cache"
    gz = la.gzip_sidecar(src, cache)
    assert gzip.decompress(gz.read_bytes()) == src.read_bytes() and gz.stat().st_size < src.stat().st_size / 10
    assert la.gzip_sidecar(src, cache) == gz  # cached
    time.sleep(0.01)
    src.write_bytes(b"MOC3" + b"\x03" * 120_000)
    os.utime(src, None)
    gz2 = la.gzip_sidecar(src, cache)
    assert gz2 != gz and gzip.decompress(gz2.read_bytes()) == src.read_bytes()


def test_live2d_route_gzips_moc_and_json_but_not_png(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fastapi = pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    import oral_coach.avatar_app as aa

    monkeypatch.setattr(aa, "find_cubism_core", lambda r: la.find_cubism_core(r, web_dir=tmp_path / "noweb", env={}))
    ctl = _controller(tmp_path)
    root = ctl.paths.root_dir
    model_dir = root / "avatars" / "tide_live2d"
    _write_model(model_dir, name="model.model3.json")
    moc = model_dir / "fish.moc3"
    moc.write_bytes(b"MOC3" + bytes(range(64)) * 4000)  # compressible, > 4 KB
    (root / "vendor").mkdir(parents=True, exist_ok=True)
    (root / "vendor" / la.CUBISM_CORE_FILENAME).write_bytes(CORE_BYTES)
    app = fastapi.FastAPI()
    aa.attach_avatar_frontend(app, ctl, with_streams=False, rtc_config_fn=lambda: {"iceServers": []})
    client = TestClient(app)

    res = client.get("/avatar/api/live2d/tide/fish.moc3", headers={"Accept-Encoding": "gzip"})
    assert res.status_code == 200 and res.headers["content-encoding"] == "gzip"
    assert res.headers["x-uncompressed-length"] == str(moc.stat().st_size)
    assert int(res.headers["content-length"]) < moc.stat().st_size / 10
    assert res.content == moc.read_bytes()  # httpx decodes it: same bytes as the file
    assert "max-age=86400" in res.headers["cache-control"] and "Accept-Encoding" in res.headers["vary"]
    plain = client.get("/avatar/api/live2d/tide/fish.moc3", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.content == moc.read_bytes()
    png = client.get("/avatar/api/live2d/tide/fish.4096/texture_00.png", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in png.headers
    assert list((root / "cache" / "live2d_gzip").glob("*.moc3.gz"))


def test_desktop_defaults_to_2048_with_a_4k_toggle() -> None:
    main = (WEB / "js" / "main.js").read_text(encoding="utf-8")
    assert "function wantHdTextures" in main and "wantMobileTextures" not in main
    assert "preferMobileTextures: mobile" in main and "const mobile = !wantHdTextures()" in main
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="texture-toggle"' in html and "省流贴图</span>" not in html
    assets = (WEB / "js" / "assets.js").read_text(encoding="utf-8")
    assert "x-uncompressed-length" in assets


def test_mobile_topbar_pills_never_wrap_and_card_tag_clears_avatar() -> None:
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    pills = re.search(r"\.badge, \.pill \{([^}]*)\}", css).group(1)
    assert "white-space: nowrap" in pills
    assert re.search(r"\.top-right \{[^}]*flex-wrap: nowrap", css)
    mobile = css[css.index("@media (max-width: 640px)") :]
    assert ".card .vrm-tag { top: 3px" in mobile and ".card { padding: 14px 4px 8px; }" in mobile
