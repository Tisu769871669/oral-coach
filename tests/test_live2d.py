"""v3: Live2D renderer config, model / Core resolution, asset downloads (mocked), no-CDN scan."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from pathlib import Path

import nbformat
import pytest

from oral_coach import live2d_assets as la
from oral_coach.characters import (
    LIVE2D_MOBILE_TEXTURE_DIR,
    character_from_dict,
    live2d_config_from_dict,
    load_characters,
    resolve_live2d_model,
)
from tests.test_avatar_app import _controller

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "oral_coach" / "web"
CORE_BYTES = b"/** Live2D Cubism Core */\nvar Live2DCubismCore;" + b" " * 60_000


def _write_model(model_dir: Path, name: str = "fish.model3.json", textures: int = 1) -> Path:
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "fish.moc3").write_bytes(b"MOC3\x05" + b"\0" * 32)
    tex = [f"fish.4096/texture_{i:02d}.png" for i in range(textures)]
    for rel in tex:
        (model_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (model_dir / rel).write_bytes(b"\x89PNG\r\n\x1a\n")
    path = model_dir / name
    path.write_text(json.dumps({"Version": 3, "FileReferences": {"Moc": "fish.moc3", "Textures": tex}}), encoding="utf-8")
    return path


# --------------------------------------------------------------- character config


def test_builtin_renderers_tide_live2d_others_sprite2d() -> None:
    chars = load_characters()
    assert chars["tide"].renderer == "live2d" and chars["tide"].sprite2d is None
    assert chars["tide"].renderer_labels["live2d"] == "小汐 Live2D"
    for cid in ("maple", "sage", "iris"):
        assert chars[cid].renderer == "sprite2d" and chars[cid].live2d is None
        assert chars[cid].sprite2d.pack_dir == f"avatars2d/{cid}"
    # nobody defaults to the legacy VRM path any more (the code is kept)
    assert all(c.renderer != "vrm" for c in chars.values())
    cfg = chars["tide"].live2d
    assert cfg.model_dir == "avatars/tide_live2d" and cfg.model_file == "model.model3.json"
    # standard Cubism parameter names; nothing in the repo depends on a particular model
    assert cfg.params["angle_x"] == "ParamAngleX" and cfg.params["mouth_open"] == "ParamMouthOpenY"
    assert cfg.emotions["happy"]["mouth_form"] == 1 and cfg.credit == ""


def test_public_payload_hides_persona_and_exposes_renderer_default() -> None:
    data = load_characters()["tide"].to_public_dict()
    assert data["renderer_default"] == "live2d" and "persona" not in data


def test_renderer_validation_and_fallbacks() -> None:
    base = {"id": "x", "persona": "p"}
    assert character_from_dict({**base, "renderer": "unity"}).renderer == "vrm"
    # live2d without a live2d block cannot work -> vrm
    assert character_from_dict({**base, "renderer": "live2d"}).renderer == "vrm"
    assert character_from_dict({**base, "renderer": "sprite2d"}).renderer == "vrm"
    ch = character_from_dict({**base, "renderer": "LIVE2D", "live2d": {"model_dir": "m"}, "renderer_labels": {"live2d": "鱼", "bad": "x"}})
    assert ch.renderer == "live2d" and ch.renderer_labels == {"live2d": "鱼", "sprite2d": "2D", "vrm": "3D"}


def test_live2d_action_validation_drops_unsafe_values() -> None:
    cfg = live2d_config_from_dict(
        {
            "model_dir": "m",
            "idle_motion": "../../etc/passwd",
            "params": {"angle_x": "AngleX", "mouth_open": "bad id!", "tail": ["T1", "no way", 3]},
            "layout": {"top": "0.1", "bottom": 9, "pad_top": 50, "nonsense": 1},
            "hide_parts": ["PartA", "<script>"],
            "mouth_gain": "nan",
            "emotions": {
                "HAPPY": {"params": {"key7": "1", "bad id": 1, "key8": "x"}, "mouth_form": 5, "hold": -3},
                "furious": {"params": {"key1": 1}},
                "thinking": {"motion": "Animation/a.motion3.json", "exit_motion": "/abs.motion3.json", "switches": {"Movement3": 1}},
                "sad": {"motion": {"group": "G", "index": "2"}, "expression": "..\\x.exp3.json"},
            },
        }
    )
    assert cfg is not None
    assert cfg.idle_motion == ""  # traversal rejected
    assert cfg.params["angle_x"] == "AngleX" and cfg.params["mouth_open"] == "ParamMouthOpenY"
    assert cfg.params["tail"] == ["T1"]
    assert cfg.layout == {"top": 0.1, "bottom": 2.0, "pad_top": 50.0}
    assert cfg.hide_parts == ("PartA",)
    assert cfg.mouth_gain == 1.6
    assert set(cfg.emotions) == {"happy", "thinking", "sad"}
    assert cfg.emotions["happy"] == {"params": {"key7": 1.0}, "mouth_form": 1.0, "hold": 0.0}
    assert cfg.emotions["thinking"] == {"motion": "Animation/a.motion3.json", "switches": {"Movement3": 1.0}}
    assert cfg.emotions["sad"] == {"motion": {"group": "G", "index": 2}}
    assert live2d_config_from_dict("nope") is None


# ------------------------------------------------------------- model resolution


def test_live2d_model_resolution_priority_and_fallback(tmp_path: Path) -> None:
    ch = load_characters()["tide"]
    root = tmp_path / "root"
    web = tmp_path / "web"
    missing = resolve_live2d_model(ch, storage_root=root, web_dir=web)
    assert not missing.available and "avatars/tide_live2d" in missing.reason

    # config path relative to web dir (e.g. a model shipped next to the page)
    web_model = _write_model(web / "avatars" / "tide_live2d", name="model.model3.json")
    res = resolve_live2d_model(ch, storage_root=root, web_dir=web)
    assert res.model_json == web_model and res.source == "config"

    # Drive copy wins over the web dir
    drive_model = _write_model(root / "avatars" / "tide_live2d", name="model.model3.json")
    res = resolve_live2d_model(ch, storage_root=root, web_dir=web)
    assert res.model_json == drive_model and res.source == "drive" and res.base_dir == drive_model.parent


def test_live2d_model_autodetect_and_broken_models(tmp_path: Path) -> None:
    ch = character_from_dict({"id": "fish", "persona": "p", "renderer": "live2d", "live2d": {}})
    root = tmp_path / "root"
    conv = root / "avatars" / "fish_live2d"
    broken = conv / "a_broken.model3.json"
    conv.mkdir(parents=True)
    broken.write_text(json.dumps({"FileReferences": {"Moc": "nope.moc3"}}), encoding="utf-8")
    assert not resolve_live2d_model(ch, storage_root=root).available  # moc missing -> unusable
    nested = _write_model(conv / "inner")
    assert resolve_live2d_model(ch, storage_root=root).model_json == nested
    no_cfg = character_from_dict({"id": "plain", "persona": "p"})
    assert not resolve_live2d_model(no_cfg, storage_root=root).available


# ------------------------------------------------------------ controller / http


def test_controller_payload_live2d_fallbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(la.CUBISM_CORE_ENV, raising=False)
    ctl = _controller(tmp_path)
    root = ctl.paths.root_dir
    import oral_coach.avatar_app as aa

    monkeypatch.setattr(aa, "find_cubism_core", lambda r: la.find_cubism_core(r, web_dir=tmp_path / "noweb", env={}))

    p = ctl.character_payload(ctl.characters["tide"])
    # no 3D option any more: missing Live2D assets -> voice-only card ("none")
    assert p["renderer"]["default"] == "live2d" and p["renderer"]["effective"] == "none"
    assert "Live2D 模型" in p["renderer"]["fallback_reason"]
    assert [o["id"] for o in p["renderer"]["options"]] == ["live2d"]

    _write_model(root / "avatars" / "tide_live2d", name="model.model3.json")
    p = ctl.character_payload(ctl.characters["tide"])
    assert p["renderer"]["effective"] == "none" and "Cubism Core" in p["renderer"]["fallback_reason"]

    (root / "vendor").mkdir(parents=True, exist_ok=True)
    (root / "vendor" / la.CUBISM_CORE_FILENAME).write_bytes(CORE_BYTES)
    p = ctl.character_payload(ctl.characters["tide"])
    assert p["renderer"]["effective"] == "live2d" and p["live2d"]["available"]
    assert p["live2d"]["model_url"] == "api/live2d/tide/" + urllib.parse.quote("model.model3.json")
    assert p["live2d"]["core_url"] == "static/vendor/live2dcubismcore.min.js"
    assert p["live2d"]["mobile_textures"] == ""
    mob = root / "avatars" / "tide_live2d" / LIVE2D_MOBILE_TEXTURE_DIR / "fish.4096"
    mob.mkdir(parents=True)
    (mob / "texture_00.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    assert ctl.character_payload(ctl.characters["tide"])["live2d"]["mobile_textures"] == LIVE2D_MOBILE_TEXTURE_DIR

    maple = ctl.character_payload(ctl.characters["maple"])
    assert maple["live2d"] is None and [o["id"] for o in maple["renderer"]["options"]] == ["sprite2d"]


def test_http_serves_core_and_model_files_safely(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fastapi = pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    import oral_coach.avatar_app as aa

    monkeypatch.setattr(aa, "find_cubism_core", lambda r: la.find_cubism_core(r, web_dir=tmp_path / "noweb", env={}))
    ctl = _controller(tmp_path)
    app = fastapi.FastAPI()
    aa.attach_avatar_frontend(app, ctl, with_streams=False, rtc_config_fn=lambda: {"iceServers": []})
    client = TestClient(app)

    assert client.get("/avatar/static/vendor/live2dcubismcore.min.js").status_code == 404
    root = ctl.paths.root_dir
    (root / "vendor").mkdir(parents=True, exist_ok=True)
    (root / "vendor" / la.CUBISM_CORE_FILENAME).write_bytes(CORE_BYTES)
    core = client.get("/avatar/static/vendor/live2dcubismcore.min.js")
    assert core.status_code == 200 and b"Live2DCubismCore" in core.content
    assert "javascript" in core.headers["content-type"]
    # bundled vendor files still come from StaticFiles
    assert client.get("/avatar/static/vendor/marked/marked.esm.js").status_code == 200

    model_dir = root / "avatars" / "tide_live2d"
    _write_model(model_dir, name="model.model3.json")
    (model_dir / "evil.js").write_text("alert(1)")
    (root / "secret.json").write_text("{}")
    url = "/avatar/api/live2d/tide/" + urllib.parse.quote("model.model3.json")
    res = client.get(url)
    assert res.status_code == 200 and res.json()["FileReferences"]["Moc"] == "fish.moc3"
    assert "max-age" in res.headers["cache-control"]
    assert client.get("/avatar/api/live2d/tide/fish.moc3").content.startswith(b"MOC3")
    assert client.get("/avatar/api/live2d/tide/fish.4096/texture_00.png").headers["content-type"] == "image/png"
    assert client.get("/avatar/api/live2d/tide/evil.js").status_code == 404
    assert client.get("/avatar/api/live2d/tide/..%2F..%2Fsecret.json").status_code == 404
    assert client.get("/avatar/api/live2d/maple/fish.moc3").status_code == 404
    assert client.get("/avatar/api/live2d/nobody/fish.moc3").status_code == 404

    cfg = client.get("/avatar/api/config").json()
    ds = next(c for c in cfg["characters"] if c["id"] == "tide")
    assert ds["renderer"]["effective"] == "live2d"


# --------------------------------------------------------------------- downloads


class FakeNet:
    def __init__(self, files: dict[str, bytes] | None = None, fail: set[str] | None = None) -> None:
        self.files = files or {}
        self.fail = fail or set()
        self.calls: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        for key in self.fail:
            if key in url:
                raise OSError(f"HTTP 404 for {url}")
        for suffix, data in self.files.items():
            if url.endswith(suffix):
                return data
        raise OSError(f"no route {url}")


def test_cubism_core_download_validates_and_caches(tmp_path: Path) -> None:
    dest = tmp_path / "vendor" / la.CUBISM_CORE_FILENAME
    bad_then_good = FakeNet({"/core/05/live2dcubismcore.min.js": b"<html>blocked</html>", "/cubismcore/live2dcubismcore.min.js": CORE_BYTES})
    status = la.ensure_cubism_core(dest, fetch=bad_then_good)
    assert status.action == "downloaded" and status.ok and dest.read_bytes() == CORE_BYTES
    assert "cubism.live2d.com/sdk-web/cubismcore/" in status.message
    assert len(bad_then_good.calls) == 2 and all(u.startswith("https://cubism.live2d.com/") for u in bad_then_good.calls)

    again = FakeNet()
    assert la.ensure_cubism_core(dest, fetch=again).action == "cached" and again.calls == []

    offline = la.ensure_cubism_core(tmp_path / "x" / "core.js", fetch=FakeNet(fail={"https"}))
    assert offline.action == "failed" and not offline.ok and not (tmp_path / "x" / "core.js").exists()


def test_official_core_urls_and_find_order(tmp_path: Path) -> None:
    assert la.CUBISM_CORE_URLS[0] == "https://cubism.live2d.com/sdk-web/core/05/live2dcubismcore.min.js"
    assert all(u.startswith("https://cubism.live2d.com/sdk-web/") for u in la.CUBISM_CORE_URLS)
    env_core = tmp_path / "env.js"
    env_core.write_bytes(CORE_BYTES)
    root_core = la.cubism_core_cache_path(tmp_path / "root")
    root_core.parent.mkdir(parents=True)
    root_core.write_bytes(CORE_BYTES)
    assert la.find_cubism_core(tmp_path / "root", web_dir=tmp_path / "w", env={la.CUBISM_CORE_ENV: str(env_core)}) == env_core
    assert la.find_cubism_core(tmp_path / "root", web_dir=tmp_path / "w", env={}) == root_core
    root_core.write_text("not the core")
    assert la.find_cubism_core(tmp_path / "root", web_dir=tmp_path / "w", env={}) is None


def test_prepare_live2d_assets_never_raises_offline(tmp_path: Path) -> None:
    def boom(url: str) -> bytes:
        raise TimeoutError("offline")

    report = la.prepare_live2d_assets(tmp_path, fetch=boom)
    assert not report.ok and report.core.action == "failed"
    assert [m.action for m in report.models] == ["skipped"]  # no model of your own: nothing to do
    text = "\n".join(report.summary_lines_zh())
    assert "失败" in text and "语音对练不受影响" in text


def test_mobile_textures_downsample_and_cache(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    model_dir = tmp_path / "fish"
    model_json = _write_model(model_dir, textures=2)
    for i in range(2):
        Image.new("RGBA", (64, 32), (10, 20, 200, 128)).save(model_dir / f"fish.4096/texture_{i:02d}.png")
    assert not la.mobile_textures_ready(model_json)
    status = la.make_mobile_textures(model_json, max_size=16)
    assert status.action == "downloaded" and la.mobile_textures_ready(model_json)
    with Image.open(model_dir / la.MOBILE_TEXTURE_DIR / "fish.4096" / "texture_01.png") as img:
        assert img.size == (16, 8) and img.mode == "RGBA"
    assert la.make_mobile_textures(model_json, max_size=16).action == "cached"


# ------------------------------------------------------------------ no CDN scan

CDN_HOSTS = re.compile(
    r"(cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com|esm\.sh|esm\.run|cdn\.skypack\.dev|"
    r"jspm\.io|ga\.jspm\.io|googleapis\.com/ajax|cdn\.bootcdn\.net|staticfile\.org|cubism\.live2d\.com)",
    re.IGNORECASE,
)
WEB_SUFFIXES = {".html", ".htm", ".js", ".mjs", ".css"}


def _web_files() -> list[Path]:
    return [p for p in WEB_DIR.rglob("*") if p.is_file() and p.suffix.lower() in WEB_SUFFIXES]


def test_no_cdn_urls_anywhere_in_web_dir() -> None:
    files = _web_files()
    assert any("vendor" in p.parts for p in files) and (WEB_DIR / "index.html") in files
    offenders = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for m in CDN_HOSTS.finditer(text):
            offenders.append(f"{path.relative_to(WEB_DIR)}: {text[max(0, m.start() - 40): m.end() + 20]!r}")
    assert not offenders, "\n".join(offenders)


def test_own_frontend_files_only_use_relative_urls() -> None:
    """Our HTML/JS (not the vendored libs) must not reference any absolute http(s) URL."""
    own = [p for p in _web_files() if "vendor" not in p.relative_to(WEB_DIR).parts]
    assert {p.name for p in own} >= {"index.html", "main.js", "stage_live2d.js", "avatar.js", "style.css"}
    url_re = re.compile(r"""(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}""")
    offenders = []
    for path in own:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if url_re.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()[:120]}")
    assert not offenders, "\n".join(offenders)
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    start = html.index('<script type="importmap">') + len('<script type="importmap">')
    imports = json.loads(html[start : html.index("</script>", start)])["imports"]
    for spec, target in imports.items():
        assert target.startswith("./static/vendor/"), (spec, target)
        assert (WEB_DIR / target[len("./static/") :]).exists() or target.endswith("/"), target


def test_vendor_readme_hashes_match_committed_files() -> None:
    readme = (WEB_DIR / "vendor" / "README.md").read_text(encoding="utf-8")
    pairs = re.findall(r"^([0-9a-f]{64})\s+(\S+)$", readme, flags=re.MULTILINE)
    assert len(pairs) >= 7
    for digest, rel in pairs:
        path = WEB_DIR / "vendor" / rel
        assert path.is_file(), rel
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, rel
    for lic in ("three", "three-vrm", "marked"):
        assert (WEB_DIR / "vendor" / lic / "LICENSE").is_file(), lic


def test_live2d_binaries_are_not_committed_and_are_gitignored() -> None:
    import subprocess

    tracked = subprocess.run(["git", "ls-files"], cwd=REPO_ROOT, capture_output=True, text=True).stdout
    assert not re.search(r"live2dcubismcore|cubism\.min\.js|\.moc3|\.model3\.json", tracked)
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "live2dcubismcore" in gitignore


# ---------------------------------------------------------------------- notebook


def test_notebook_cell3_live2d_is_optional_and_never_breaks() -> None:
    nb = nbformat.read(str(REPO_ROOT / "oral_coach.ipynb"), as_version=4)
    from tests.notebook_paths import notebook_code_path

    cell3 = notebook_code_path(2)
    assert "prepare_live2d_assets" in cell3 and "DOWNLOAD_LIVE2D" in cell3
    assert "LIVE2D_PHONE_TEXTURES_2048" in cell3
    assert "except Exception" in cell3  # never stops the notebook
