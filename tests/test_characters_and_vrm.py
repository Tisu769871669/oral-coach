"""Character config loading/fallback and VRM path resolution."""

from __future__ import annotations

import json
import struct
from pathlib import Path

from oral_coach.characters import (
    CHARACTER_ORDER,
    FALLBACK_CHARACTER,
    PLACEHOLDER_VRM,
    character_from_dict,
    get_character,
    load_characters,
    resolve_vrm_path,
)
from oral_coach.prompts import build_coach_system_prompt
from oral_coach.tts import KOKORO_VOICES

FORBIDDEN_LOGO_WORDS = ("logo", "trademark", "™", "®")


def test_builtin_four_characters_load_in_order() -> None:
    warnings: list[str] = []
    chars = load_characters(warnings=warnings)
    assert warnings == []
    assert tuple(chars) == CHARACTER_ORDER == ("maple", "sage", "iris", "tide")
    assert chars["maple"].theme.primary.upper() == "#C4633F"
    assert chars["sage"].theme.primary.upper() == "#3F8F74"
    assert chars["tide"].theme.primary.upper() == "#2F7FB8"
    assert chars["tide"].display_name == "小汐"
    assert len(chars["iris"].theme.stage_gradient) >= 3  # blue -> purple -> pink
    for char in chars.values():
        assert char.kokoro_voice in KOKORO_VOICES
        assert char.moshi_voice in ("female", "male")
        assert char.persona.startswith("You are ")
        assert char.vrm.endswith(f"{char.id}.vrm")
        public = json.dumps(char.to_public_dict(), ensure_ascii=False)
        assert "persona" not in public  # system prompt stays server-side
        assert not any(word in public.lower() for word in FORBIDDEN_LOGO_WORDS)


def test_personas_keep_coaching_mainline() -> None:
    for char in load_characters().values():
        prompt = build_coach_system_prompt("free_talk", persona=char.persona, emotion_tags=True)
        assert prompt.startswith(char.persona)
        assert "1 to 3 natural sentences" in prompt
        assert "follow-up question" in prompt
        assert "NEVER interrupt the conversation to correct" in prompt
        assert "[happy]" in prompt


def test_broken_and_invalid_files_are_skipped_with_warning(tmp_path: Path) -> None:
    (tmp_path / "good.json").write_text(
        json.dumps({"id": "good", "persona": "You are Good-chan.", "theme": {"primary": "not-a-color"}}),
        encoding="utf-8",
    )
    (tmp_path / "broken.json").write_text("{ not json", encoding="utf-8")
    (tmp_path / "nopersona.json").write_text(json.dumps({"id": "nopersona"}), encoding="utf-8")
    warnings: list[str] = []
    chars = load_characters(tmp_path, warnings=warnings)
    assert list(chars) == ["good"]
    assert chars["good"].theme.primary == "#C4633F"  # bad colour repaired to default
    assert len(warnings) == 2


def test_empty_config_dir_falls_back_to_builtin(tmp_path: Path) -> None:
    warnings: list[str] = []
    chars = load_characters(tmp_path / "missing", warnings=warnings)
    assert list(chars) == [FALLBACK_CHARACTER.id]
    assert warnings


def test_drive_override_merges_partial_fields(tmp_path: Path) -> None:
    override = tmp_path / "characters"
    override.mkdir()
    (override / "sage.json").write_text(
        json.dumps({"id": "sage", "kokoro_voice": "af_nova", "theme": {"secondary": "#123456"}}),
        encoding="utf-8",
    )
    (override / "extra.json").write_text(
        json.dumps({"id": "extra", "display_name": "Extra", "persona": "You are Extra-chan."}),
        encoding="utf-8",
    )
    chars = load_characters(override_dir=override)
    assert chars["sage"].kokoro_voice == "af_nova"
    assert chars["sage"].theme.secondary == "#123456"
    assert chars["sage"].theme.primary.upper() == "#3F8F74"  # untouched fields survive
    assert chars["sage"].persona.startswith("You are Sage")
    assert list(chars)[-1] == "extra"


def test_soft_errors_are_repaired() -> None:
    char = character_from_dict(
        {
            "id": "Soft",
            "persona": "You are Soft-chan.",
            "kokoro_voice": "zz_unknown",
            "kokoro_speed": "fast",
            "moshi_voice": "robot",
            "default_emotion": "furious",
            "motion": {"energy": "1.2", "bad": "x"},
        }
    )
    assert char.id == "soft"
    assert char.kokoro_voice == "af_heart"
    assert char.kokoro_speed == 1.0
    assert char.moshi_voice == "female"
    assert char.default_emotion == "neutral"
    assert char.motion == {"energy": 1.2}


def test_get_character_fallbacks() -> None:
    chars = load_characters()
    assert get_character(chars, "SAGE").id == "sage"
    assert get_character(chars, "nobody").id == "maple"
    assert get_character({}, "x") is FALLBACK_CHARACTER


# ------------------------------------------------------------------ VRM paths


def _touch_vrm(path: Path, size: int = 16) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"glTF" + b"\0" * (size - 4))
    return path


def test_vrm_prefers_user_model_on_drive(tmp_path: Path) -> None:
    chars = load_characters()
    drive_vrm = _touch_vrm(tmp_path / "avatars" / "tide.vrm")
    res = resolve_vrm_path(chars["tide"], storage_root=tmp_path)
    assert res.path == drive_vrm and res.source == "drive" and not res.is_placeholder
    # Other characters without their own file share the placeholder.
    other = resolve_vrm_path(chars["sage"], storage_root=tmp_path)
    assert other.is_placeholder and other.path == PLACEHOLDER_VRM


def test_vrm_config_path_relative_to_web_dir_and_absolute(tmp_path: Path) -> None:
    web = tmp_path / "web"
    in_repo = _touch_vrm(web / "avatars" / "maple.vrm")
    chars = load_characters()
    res = resolve_vrm_path(chars["maple"], storage_root=tmp_path / "drive", web_dir=web)
    assert res.path == in_repo and res.source == "config"

    absolute = _touch_vrm(tmp_path / "elsewhere" / "mine.vrm")
    char = character_from_dict({"id": "abs", "persona": "You are Abs-chan.", "vrm": str(absolute)})
    assert resolve_vrm_path(char, storage_root=None).path == absolute


def test_vrm_ignores_empty_or_wrong_extension(tmp_path: Path) -> None:
    (tmp_path / "avatars").mkdir()
    (tmp_path / "avatars" / "iris.vrm").write_bytes(b"")
    (tmp_path / "avatars" / "iris.glb").write_bytes(b"glTF....")
    res = resolve_vrm_path(load_characters()["iris"], storage_root=tmp_path)
    assert res.is_placeholder


def test_vrm_no_storage_root_uses_placeholder() -> None:
    res = resolve_vrm_path(load_characters()["maple"], storage_root=None)
    assert res.is_placeholder and res.path == PLACEHOLDER_VRM


def test_bundled_placeholder_is_redistributable_vrm() -> None:
    data = PLACEHOLDER_VRM.read_bytes()
    magic, _version, _length = struct.unpack("<4sII", data[:12])
    chunk_len, chunk_type = struct.unpack("<I4s", data[12:20])
    assert magic == b"glTF" and chunk_type == b"JSON"
    gltf = json.loads(data[20 : 20 + chunk_len])
    meta = gltf["extensions"]["VRMC_vrm"]["meta"]
    assert meta["allowRedistribution"] is True
    assert meta["avatarPermission"] == "everyone"
    assert meta["licenseUrl"] == "https://vrm.dev/licenses/1.0/"
    presets = gltf["extensions"]["VRMC_vrm"]["expressions"]["preset"]
    for name in ("happy", "relaxed", "surprised", "sad", "blink", "aa", "ih", "ou"):
        assert name in presets
