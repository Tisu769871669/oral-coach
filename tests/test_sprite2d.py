"""v3: 2D sprite packs — manifest parsing / validation, path fallback, emotion mapping, routes."""

from __future__ import annotations

import json
import shutil
import struct
from pathlib import Path

import pytest

from oral_coach.characters import character_from_dict, load_characters, sprite2d_config_from_dict
from oral_coach.emotion import EMOTIONS, normalize_emotion
from oral_coach.sprite2d import (
    SPRITE_EXPRESSIONS,
    attribution_text,
    image_size,
    public_manifest,
    resolve_sprite2d_pack,
    validate_pack,
)
from tests.test_avatar_app import _controller

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "sprite2d" / "testpack"


def _pack(tmp_path: Path, name: str = "pack") -> Path:
    dst = tmp_path / name
    shutil.copytree(FIXTURE, dst)
    return dst


def _edit(pack: Path, **changes) -> None:
    path = pack / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    path.write_text(json.dumps(data), encoding="utf-8")


# ------------------------------------------------------------------- manifest


def test_fixture_pack_is_valid_and_complete() -> None:
    check = validate_pack(FIXTURE, expected_id="testpack")
    assert check.ok, check.errors
    assert check.warnings == []
    m = check.manifest
    assert m["canvas"] == {"width": 120, "height": 200}
    assert set(m["expressions"]) == set(SPRITE_EXPRESSIONS)
    assert m["expression_capabilities"]["happy"]["allow_base_blink"] is False
    assert m["expression_capabilities"]["sad"] == {
        "has_blink": False,
        "has_mouth": False,
        "fallback_mouth_to_base": True,
        "allow_base_blink": True,
    }
    assert m["parts"]["items"][0]["pivot"] == [10.0, 14.0]
    assert len(check.files) == 16  # base + 2 blink + 4 mouth + 7 expressions + base_without_parts + 1 part
    assert image_size(FIXTURE / "base.png") == (120, 200)


def test_missing_fields_are_reported_one_by_one(tmp_path: Path) -> None:
    pack = _pack(tmp_path)
    _edit(pack, attribution=None, anchor=None, canvas=None, mouth={"half": "mouth_half.png"}, version=None)
    check = validate_pack(pack)
    assert not check.ok and check.manifest is None
    text = "\n".join(check.errors)
    for needle in ("attribution 缺失", "anchor 缺失", "canvas 缺失", "mouth 缺少 a / i / o", "version 缺失"):
        assert needle in text, text


def test_canvas_size_mismatch_names_the_frame(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    pack = _pack(tmp_path)
    Image.new("RGBA", (100, 200)).save(pack / "blink_half.png")
    check = validate_pack(pack)
    assert not check.ok
    assert any("blink_half.png" in e and "100×200" in e and "120×200" in e for e in check.errors), check.errors


def test_boxes_files_and_traversal_are_checked(tmp_path: Path) -> None:
    pack = _pack(tmp_path)
    _edit(
        pack,
        face_box={"x": 100, "y": 10, "width": 50, "height": 10},
        base="../outside.png",
        expressions={"happy": "expr_happy.png", "smug": "expr_happy.png", "sad": "missing.png"},
    )
    check = validate_pack(pack)
    text = "\n".join(check.errors)
    assert "face_box" in text and "超出画布 120×200" in text
    assert "base 缺失或路径无效" in text
    assert "missing.png: 文件不存在" in text
    assert any("未知表情 'smug'" in w for w in check.warnings)
    assert any("缺少表情" in w for w in check.warnings)


def test_capabilities_must_match_frames_and_subsets_are_supported(tmp_path: Path) -> None:
    pack = _pack(tmp_path)
    caps = {"happy": {"has_mouth": True}}
    _edit(pack, expression_capabilities=caps)
    assert any("has_mouth 为 true" in e for e in validate_pack(pack).errors)
    _edit(
        pack,
        expression_capabilities=caps,
        expressions={
            "happy": {
                "image": "expr_happy.png",
                "mouth": {"half": "mouth_half.png", "a": "mouth_a.png", "i": "mouth_i.png", "o": "mouth_o.png"},
            }
        },
    )
    check = validate_pack(pack)
    assert check.ok, check.errors
    assert check.manifest["expressions"]["happy"]["mouth"]["a"] == "mouth_a.png"
    assert check.manifest["expression_capabilities"]["happy"]["has_mouth"] is True


def test_webp_header_sizes(tmp_path: Path) -> None:
    lossless = tmp_path / "l.webp"
    bits = (899) | (1599 << 14)
    lossless.write_bytes(b"RIFF\0\0\0\0WEBPVP8L\0\0\0\0\x2f" + struct.pack("<I", bits) + b"\0" * 16)
    assert image_size(lossless) == (900, 1600)
    extended = tmp_path / "x.webp"
    extended.write_bytes(b"RIFF\0\0\0\0WEBPVP8X\0\0\0\0\0\0\0\0" + (899).to_bytes(3, "little") + (1599).to_bytes(3, "little") + b"\0" * 10)
    assert image_size(extended) == (900, 1600)
    assert image_size(tmp_path / "nope.webp") is None


def test_public_manifest_turns_files_into_urls() -> None:
    check = validate_pack(FIXTURE)
    pub = public_manifest(check, "api/sprite2d/maple")
    assert pub["base"] == "api/sprite2d/maple/base.png"
    assert pub["mouth"]["a"] == "api/sprite2d/maple/mouth_a.png"
    assert pub["expressions"]["happy"]["image"] == "api/sprite2d/maple/expr_happy.png"
    assert pub["parts"]["items"][0]["file"] == "api/sprite2d/maple/parts/star.png"
    assert pub["total_bytes"] == check.total_bytes > 0
    assert attribution_text({"artist": "Some Artist", "original_design": "Some Designer", "license": "CC BY-NC-SA 4.0"}) == (
        "立绘：Some Artist · 原设计：Some Designer · CC BY-NC-SA 4.0"
    )


# ------------------------------------------------------------------ resolution


def test_pack_resolution_drive_first_then_config_with_fallback(tmp_path: Path) -> None:
    root = tmp_path / "root"
    web = tmp_path / "web"
    missing = resolve_sprite2d_pack("maple", "avatars2d/maple", storage_root=root, web_dir=web)
    assert not missing.available and "avatars2d/maple/manifest.json" in missing.reason

    web_pack = _pack(web / "avatars2d", "maple")
    res = resolve_sprite2d_pack("maple", "avatars2d/maple", storage_root=root, web_dir=web)
    assert res.available and res.source == "config" and res.pack_dir == web_pack

    drive_pack = _pack(root / "avatars2d", "maple")
    res = resolve_sprite2d_pack("maple", "avatars2d/maple", storage_root=root, web_dir=web)
    assert res.available and res.source == "drive" and res.pack_dir == drive_pack
    assert any("testpack" in w for w in res.check.warnings)  # id mismatch is only a warning

    # a broken Drive pack falls back to the configured one, and says why
    _edit(drive_pack, canvas={"width": 0, "height": 0})
    res = resolve_sprite2d_pack("maple", "avatars2d/maple", storage_root=root, web_dir=web)
    assert res.available and res.pack_dir == web_pack and res.notes and "canvas" in res.notes[0]
    shutil.rmtree(web_pack)
    res = resolve_sprite2d_pack("maple", "avatars2d/maple", storage_root=root, web_dir=web)
    assert not res.available and "素材包校验失败" in res.reason


# ------------------------------------------------------------- emotion mapping


def test_builtin_sprite_emotion_mapping() -> None:
    for cid in ("maple", "sage", "iris"):
        cfg = load_characters()[cid].sprite2d
        assert cfg.emotions["thinking"] == "thinking"
        assert cfg.emotions["embarrassed"] == "embarrassed" and cfg.emotions["speechless"] == "speechless"
        assert cfg.emotions["error"] == "embarrassed"
        assert cfg.emotions["relaxed"] == "" and cfg.emotions["neutral"] == ""
        assert set(cfg.emotions.values()) <= set(SPRITE_EXPRESSIONS) | {""}
        assert cfg.speak_mode == "overlay"


def test_sprite_config_validation() -> None:
    cfg = sprite2d_config_from_dict(
        {
            "pack_dir": "x",
            "emotions": {"HAPPY": "Happy", "sad": "crying", "thinking": None, "bogus": "happy", "error": "angry"},
            "speak_mode": "shout",
            "hold": 999,
            "layout": {"pad_top": 50, "scale": 9, "x": 0.4, "junk": 1},
        }
    )
    assert cfg.emotions == {"happy": "happy", "thinking": "", "error": "angry"}
    assert cfg.speak_mode == "overlay" and cfg.hold == 60.0
    assert cfg.layout == {"pad_top": 50.0, "scale": 3.0, "x": 0.4}
    assert sprite2d_config_from_dict(None) is None
    ch = character_from_dict({"id": "x", "persona": "p", "renderer": "sprite2d", "sprite2d": {"speak_mode": "base_face"}})
    assert ch.renderer == "sprite2d" and ch.sprite2d.speak_mode == "base_face"


def test_new_coach_emotions_parse_from_llm_tags() -> None:
    assert {"embarrassed", "speechless"} <= set(EMOTIONS)
    assert normalize_emotion("awkward") == "embarrassed"
    assert normalize_emotion("Flustered") == "embarrassed"
    assert normalize_emotion("deadpan") == "speechless"
    from oral_coach.prompts import EMOTION_TAG_INSTRUCTION

    assert "[embarrassed]" in EMOTION_TAG_INSTRUCTION and "[speechless]" in EMOTION_TAG_INSTRUCTION


# ----------------------------------------------------------------- controller


def test_controller_sprite_payload_and_card_fallback(tmp_path: Path) -> None:
    ctl = _controller(tmp_path)
    p = ctl.character_payload(ctl.characters["iris"])
    assert p["renderer"] == {
        "default": "sprite2d",
        "effective": "none",
        "fallback_reason": p["sprite2d"]["reason"],
        "options": [{"id": "sprite2d", "label": "2D", "available": False, "reason": p["sprite2d"]["reason"]}],
    }
    assert "avatars2d/iris" in p["sprite2d"]["reason"]
    assert p["vrm"]["url"]  # legacy VRM info still there, just not offered
    _pack(ctl.paths.root_dir / "avatars2d", "iris")
    p = ctl.character_payload(ctl.characters["iris"])
    assert p["renderer"]["effective"] == "sprite2d"
    assert p["sprite2d"]["manifest"]["base"] == "api/sprite2d/iris/base.png"
    assert p["sprite2d"]["credit"] == "立绘：oral-coach tests · CC0-1.0"
    assert p["sprite2d"]["emotions"]["thinking"] == "thinking"


def test_sprite_routes_serve_only_pack_images(tmp_path: Path) -> None:
    fastapi = pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from oral_coach.avatar_app import attach_avatar_frontend

    ctl = _controller(tmp_path)
    root = ctl.paths.root_dir
    pack = _pack(root / "avatars2d", "maple")
    (pack / "evil.html").write_text("<script>x</script>")
    (root / "avatars2d" / "secret.png").write_bytes(b"\x89PNG")
    app = fastapi.FastAPI()
    attach_avatar_frontend(app, ctl, with_streams=False, rtc_config_fn=lambda: {"iceServers": []})
    client = TestClient(app)
    res = client.get("/avatar/api/sprite2d/maple/base.png")
    assert res.status_code == 200 and res.headers["content-type"] == "image/png"
    assert client.get("/avatar/api/sprite2d/maple/parts/star.png").status_code == 200
    assert client.get("/avatar/api/sprite2d/maple/manifest.json").json()["id"] == "testpack"
    assert client.get("/avatar/api/sprite2d/maple/evil.html").status_code == 404
    assert client.get("/avatar/api/sprite2d/maple/..%2Fsecret.png").status_code == 404
    assert client.get("/avatar/api/sprite2d/sage/base.png").status_code == 404  # no pack for sage
    assert client.get("/avatar/api/sprite2d/tide/base.png").status_code == 404  # not a sprite character
    cfg = client.get("/avatar/api/config").json()
    by_id = {c["id"]: c for c in cfg["characters"]}
    assert by_id["maple"]["renderer"]["effective"] == "sprite2d"
    assert by_id["sage"]["renderer"]["effective"] == "none"
    assert "embarrassed" in cfg["emotions"]


def test_frontend_has_no_3d_switch_by_default_and_card_fallback() -> None:
    web = Path(__file__).resolve().parent.parent / "oral_coach" / "web"
    main = (web / "js" / "main.js").read_text(encoding="utf-8")
    assert 'import("./stage_sprite2d.js")' in main and "showCard" in main
    html = (web / "index.html").read_text(encoding="utf-8")
    assert 'id="avatar-card"' in html and 'id="credit"' in html


def test_notebook_cell3_reports_sprite_packs() -> None:
    import nbformat

    nb = nbformat.read(str(Path(__file__).resolve().parent.parent / "oral_coach.ipynb"), as_version=4)
    from tests.notebook_paths import notebook_code_path

    cell3 = notebook_code_path(2)
    assert "resolve_sprite2d_pack" in cell3 and "avatars2d" in cell3
