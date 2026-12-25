"""Avatar character configs (小枫 / 阿青 / 小鸢 / 小汐) + model resolution.

Each character lives in ``oral_coach/characters/<id>.json``. Users can override any
field (or add a brand-new character) by dropping ``<id>.json`` into
``<storage root>/characters/`` on Google Drive, and supply their own model as
``<storage root>/avatars/<id>.vrm`` (default root: ``/MyDrive/oral-coach``).

v3: a character picks a default ``renderer`` — ``"vrm"`` (three.js + three-vrm) or
``"live2d"`` (pixi.js + pixi-live2d-display, Cubism 4/5 ``*.model3.json``). A Live2D
character keeps its VRM as a switchable alternative and as the automatic fallback when
the Live2D model or the Cubism Core is missing.

Pure Python + stdlib only: importable without gradio/fastapi/torch.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from oral_coach.emotion import EMOTIONS

CHARACTERS_DIR = Path(__file__).resolve().parent
PACKAGE_DIR = CHARACTERS_DIR.parent
WEB_DIR = PACKAGE_DIR / "web"
PLACEHOLDER_VRM = WEB_DIR / "models" / "placeholder.vrm"

DEFAULT_CHARACTER_ID = "maple"
CHARACTER_ORDER: tuple[str, ...] = ("maple", "sage", "iris", "tide")

DEFAULT_KOKORO_VOICE = "af_heart"
# live2d: pixi + untitled-pixi-live2d-engine (小汐); sprite2d: 2D chibi sprite packs
# (Maple / Sage / Iris); vrm: the v2 three-vrm path, kept as an optional legacy renderer.
RENDERERS: tuple[str, ...] = ("live2d", "sprite2d", "vrm")
DEFAULT_RENDERER = "vrm"
DEFAULT_RENDERER_LABELS: dict[str, str] = {"live2d": "Live2D", "sprite2d": "2D", "vrm": "3D"}
SPRITE2D_SPEAK_MODES: tuple[str, ...] = ("overlay", "base_face")
_SPRITE2D_LAYOUT_KEYS = ("scale", "pad_top", "pad_bottom", "portrait_pad_bottom", "x")
# Semantic slot -> Live2D parameter id(s) driven by the page (standard Cubism ids by default).
DEFAULT_LIVE2D_PARAMS: dict[str, Any] = {
    "angle_x": "ParamAngleX",
    "angle_y": "ParamAngleY",
    "angle_z": "ParamAngleZ",
    "body_x": "ParamBodyAngleX",
    "body_y": "ParamBodyAngleY",
    "body_z": "ParamBodyAngleZ",
    "breath": "ParamBreath",
    "eye_l": "ParamEyeLOpen",
    "eye_r": "ParamEyeROpen",
    "eye_smile": "",
    "eye_ball_x": "ParamEyeBallX",
    "eye_ball_y": "ParamEyeBallY",
    "brow_l": "ParamBrowLY",
    "brow_r": "ParamBrowRY",
    "brow_inner": "",
    "mouth_open": "ParamMouthOpenY",
    "mouth_form": "ParamMouthForm",
    "swing": [],
    "tail": [],
}
_LIVE2D_LIST_SLOTS = ("swing", "tail")
# Framing: the part of the model (fractions of its height/width) kept in view.
_LIVE2D_LAYOUT_KEYS = ("top", "bottom", "portrait_top", "portrait_bottom", "x", "pad_top", "pad_bottom")
LIVE2D_EMOTION_KEYS: tuple[str, ...] = (*EMOTIONS, "error")
# Where the notebook writes the downsampled phone textures inside a Live2D model dir.
LIVE2D_MOBILE_TEXTURE_DIR = "_mobile_2048"
_PARAM_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,31}$")


@dataclass(frozen=True)
class CharacterTheme:
    primary: str = "#C4633F"
    secondary: str = "#F3C9AE"
    text: str = "#2B2B2B"
    stage_gradient: tuple[str, ...] = ("#FFF6EF", "#F7DCC8")


@dataclass(frozen=True)
class Live2DConfig:
    """Where a character's Live2D model lives and how the page should drive it.

    ``model_dir`` is absolute, or relative to the storage root (Drive) and then to
    ``oral_coach/web/``. ``model_file`` names the ``*.model3.json`` inside it (empty =
    auto-detect). ``idle_motion`` (path relative to the model dir) loops while nothing else
    plays. ``emotions`` maps the Coach emotions (plus ``error``) to *actions*::

        {"params": {"key7": 1, "EyeSmile": 0.6}, "switches": {"Movement3": 1},
         "mouth_form": 0.8, "brow": 0.3,
         "motion": "Animation/x.motion3.json", "exit_motion": "Animation/y.motion3.json",
         "expression": "Exp3/z.exp3.json", "hold": 5}

    Motion / expression files that the model3.json does not list are registered on the fly.
    """

    model_dir: str = ""
    model_file: str = ""
    idle_motion: str = ""
    params: Mapping[str, Any] = field(default_factory=lambda: dict(DEFAULT_LIVE2D_PARAMS))
    layout: Mapping[str, float] = field(default_factory=dict)
    emotions: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    greeting: Mapping[str, Any] = field(default_factory=dict)
    hide_parts: tuple[str, ...] = ()
    mouth_gain: float = 1.6
    credit: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "credit": self.credit,
            "idle_motion": self.idle_motion,
            "params": {k: (list(v) if isinstance(v, (list, tuple)) else v) for k, v in self.params.items()},
            "layout": dict(self.layout),
            "emotions": {k: dict(v) for k, v in self.emotions.items()},
            "greeting": dict(self.greeting),
            "hide_parts": list(self.hide_parts),
            "mouth_gain": self.mouth_gain,
        }


@dataclass(frozen=True)
class Sprite2DConfig:
    """2D chibi sprite pack + how Coach emotions map onto its expressions.

    ``pack_dir``: absolute, or relative to the storage root and then ``oral_coach/web/``;
    ``<root>/avatars2d/<id>/`` on Drive always wins. ``emotions`` maps Coach emotions (plus
    ``error``) to a pack expression name, ``""`` = neutral base face. ``speak_mode``: when an
    expression has no mouth frames of its own, ``overlay`` pastes the base mouth into
    ``mouth_box``; ``base_face`` shows the base face while she talks.
    """

    pack_dir: str = ""
    emotions: Mapping[str, str] = field(default_factory=dict)
    speak_mode: str = "overlay"
    hold: float = 6.0
    layout: Mapping[str, float] = field(default_factory=dict)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "emotions": dict(self.emotions),
            "speak_mode": self.speak_mode,
            "hold": self.hold,
            "layout": dict(self.layout),
        }


@dataclass(frozen=True)
class Character:
    """One switchable AI 搭档 persona."""

    id: str
    display_name: str
    name_en: str
    persona: str
    nickname: str = ""
    tagline_zh: str = ""
    emoji: str = ""
    theme: CharacterTheme = field(default_factory=CharacterTheme)
    kokoro_voice: str = DEFAULT_KOKORO_VOICE
    kokoro_speed: float = 1.0
    moshi_voice: str = "female"
    vrm: str = ""
    motion: Mapping[str, float] = field(default_factory=dict)
    default_emotion: str = "neutral"
    openers: Mapping[str, str] = field(default_factory=dict)
    renderer: str = DEFAULT_RENDERER
    renderer_labels: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_RENDERER_LABELS))
    live2d: Live2DConfig | None = None
    sprite2d: Sprite2DConfig | None = None

    def to_public_dict(self) -> dict[str, Any]:
        """JSON-safe subset sent to the browser (persona prompt stays server-side)."""
        return {
            "id": self.id,
            "display_name": self.display_name,
            "name_en": self.name_en,
            "nickname": self.nickname,
            "tagline_zh": self.tagline_zh,
            "emoji": self.emoji,
            "theme": {
                "primary": self.theme.primary,
                "secondary": self.theme.secondary,
                "text": self.theme.text,
                "stage_gradient": list(self.theme.stage_gradient),
            },
            "kokoro_voice": self.kokoro_voice,
            "moshi_voice": self.moshi_voice,
            "motion": dict(self.motion),
            "default_emotion": self.default_emotion,
            "renderer_default": self.renderer,
            "renderer_labels": dict(self.renderer_labels),
        }


# Last-resort character so the app always has someone to talk to, even if every
# JSON file is missing or broken.
FALLBACK_CHARACTER = Character(
    id=DEFAULT_CHARACTER_ID,
    display_name="小枫",
    name_en="Maple",
    persona=(
        "You are Maple, a gentle, thoughtful and well-read big-sister type English "
        "speaking partner. You listen patiently and ask curious follow-up questions."
    ),
    tagline_zh="温柔知性的大姐姐",
    emoji="📖",
    theme=CharacterTheme(),
    vrm="avatars/maple.vrm",
    default_emotion="relaxed",
)


class CharacterConfigError(ValueError):
    """Raised for a character JSON that cannot be used at all."""


def _valid_color(value: Any, default: str) -> str:
    if isinstance(value, str) and _HEX_COLOR_RE.match(value.strip()):
        return value.strip()
    return default


def _known_voices() -> set[str]:
    try:
        from oral_coach.tts import KOKORO_VOICES

        return set(KOKORO_VOICES)
    except Exception:  # pragma: no cover - tts only needs numpy
        return {DEFAULT_KOKORO_VOICE}


def _float_in(value: Any, lo: float, hi: float) -> float | None:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num:  # NaN
        return None
    return min(hi, max(lo, num))


def _str_tuple(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(v).strip() for v in value if isinstance(v, str) and str(v).strip())


def _rel_asset_path(value: Any) -> str:
    """A relative path inside the model dir (no traversal / absolute paths)."""
    if not isinstance(value, str):
        return ""
    path = value.strip().replace("\\", "/")
    if not path or path.startswith("/") or ".." in path.split("/") or ":" in path:
        return ""
    return path


def _live2d_motion_ref(value: Any) -> str | dict[str, Any] | None:
    if isinstance(value, str):
        return _rel_asset_path(value) or None
    if isinstance(value, Mapping) and isinstance(value.get("group"), str):
        try:
            index = int(value.get("index", 0))
        except (TypeError, ValueError):
            index = 0
        return {"group": value["group"], "index": max(0, index)}
    return None


def _live2d_action(raw: Any) -> dict[str, Any]:
    """Validate one emotion action; unknown keys are dropped, bad values ignored."""
    if not isinstance(raw, Mapping):
        return {}
    action: dict[str, Any] = {}
    for key in ("motion", "exit_motion"):
        ref = _live2d_motion_ref(raw.get(key))
        if ref is not None:
            action[key] = ref
    expression = _rel_asset_path(raw.get("expression")) if raw.get("expression") else ""
    if expression:
        action["expression"] = expression
    for key in ("mouth_form", "brow"):
        if key in raw:
            val = _float_in(raw.get(key), -1.0, 1.0)
            if val is not None:
                action[key] = val
    if "hold" in raw:
        hold = _float_in(raw.get("hold"), 0.0, 60.0)
        if hold is not None:
            action["hold"] = hold
    # "params" fade smoothly; "switches" flip half-way through the fade (art swaps such as
    # the raised-finger arm, where a cross-fade would show two ghostly arms).
    for key in ("params", "switches"):
        raw_params = raw.get(key)
        if isinstance(raw_params, Mapping):
            params = {}
            for pid, val in raw_params.items():
                num = _float_in(val, -100.0, 100.0)
                if isinstance(pid, str) and _PARAM_ID_RE.match(pid) and num is not None:
                    params[pid] = num
            if params:
                action[key] = params
    return action


def live2d_config_from_dict(raw: Any) -> Live2DConfig | None:
    """Validate the ``live2d`` block of a character config (``None`` if unusable)."""
    if not isinstance(raw, Mapping):
        return None
    params: dict[str, Any] = dict(DEFAULT_LIVE2D_PARAMS)
    raw_params = raw.get("params")
    if isinstance(raw_params, Mapping):
        for key, val in raw_params.items():
            key = str(key)
            if key in _LIVE2D_LIST_SLOTS:
                params[key] = [v for v in _str_tuple(val) if _PARAM_ID_RE.match(v)]
            elif isinstance(val, str) and (not val.strip() or _PARAM_ID_RE.match(val.strip())):
                params[key] = val.strip()
            elif val is None:
                params[key] = ""
    layout: dict[str, float] = {}
    raw_layout = raw.get("layout")
    if isinstance(raw_layout, Mapping):
        for key in _LIVE2D_LAYOUT_KEYS:
            if key in raw_layout:
                bounds = (0.0, 400.0) if key.startswith("pad_") else (-1.0, 2.0)
                val = _float_in(raw_layout.get(key), *bounds)
                if val is not None:
                    layout[key] = val
    emotions: dict[str, dict[str, Any]] = {}
    raw_emotions = raw.get("emotions")
    if isinstance(raw_emotions, Mapping):
        for emo, act in raw_emotions.items():
            emo = str(emo).strip().lower()
            if emo in LIVE2D_EMOTION_KEYS:
                emotions[emo] = _live2d_action(act)
    gain = _float_in(raw.get("mouth_gain", 1.6), 0.1, 6.0)
    return Live2DConfig(
        model_dir=str(raw.get("model_dir", "") or "").strip(),
        model_file=str(raw.get("model_file", "") or "").strip(),
        idle_motion=_rel_asset_path(raw.get("idle_motion")),
        params=params,
        layout=layout,
        emotions=emotions,
        greeting=_live2d_action(raw.get("greeting")),
        hide_parts=tuple(v for v in _str_tuple(raw.get("hide_parts")) if _PARAM_ID_RE.match(v)),
        mouth_gain=1.6 if gain is None else gain,
        credit=str(raw.get("credit", "") or "").strip()[:200],
    )


def sprite2d_config_from_dict(raw: Any) -> Sprite2DConfig | None:
    """Validate the ``sprite2d`` block of a character config (``None`` if unusable)."""
    from oral_coach.sprite2d import SPRITE_EXPRESSIONS

    if not isinstance(raw, Mapping):
        return None
    emotions: dict[str, str] = {}
    raw_emotions = raw.get("emotions")
    if isinstance(raw_emotions, Mapping):
        for emo, expr in raw_emotions.items():
            emo = str(emo).strip().lower()
            if emo not in LIVE2D_EMOTION_KEYS:
                continue
            expr = "" if expr is None else str(expr).strip().lower()
            if expr in ("", "neutral", "base"):
                emotions[emo] = ""
            elif expr in SPRITE_EXPRESSIONS:
                emotions[emo] = expr
    speak_mode = str(raw.get("speak_mode", "overlay")).strip().lower()
    if speak_mode not in SPRITE2D_SPEAK_MODES:
        speak_mode = "overlay"
    hold = _float_in(raw.get("hold", 6.0), 0.5, 60.0)
    layout: dict[str, float] = {}
    raw_layout = raw.get("layout")
    if isinstance(raw_layout, Mapping):
        for key in _SPRITE2D_LAYOUT_KEYS:
            if key in raw_layout:
                bounds = (0.0, 400.0) if key.endswith("pad_top") or key.endswith("pad_bottom") else (0.2, 3.0)
                if key == "x":
                    bounds = (0.0, 1.0)
                val = _float_in(raw_layout.get(key), *bounds)
                if val is not None:
                    layout[key] = val
    return Sprite2DConfig(
        pack_dir=str(raw.get("pack_dir", "") or "").strip(),
        emotions=emotions,
        speak_mode=speak_mode,
        hold=6.0 if hold is None else hold,
        layout=layout,
    )


def character_from_dict(data: Mapping[str, Any]) -> Character:
    """Validate a raw mapping into a :class:`Character`, repairing soft errors.

    Hard errors (no usable id / persona) raise :class:`CharacterConfigError`;
    soft errors (bad colour, unknown voice, odd speed) fall back to safe defaults.
    """
    if not isinstance(data, Mapping):
        raise CharacterConfigError("character config must be a JSON object")
    char_id = str(data.get("id", "")).strip().lower()
    if not _ID_RE.match(char_id):
        raise CharacterConfigError(f"invalid character id: {char_id!r}")
    persona = str(data.get("persona", "")).strip()
    if not persona:
        raise CharacterConfigError(f"character {char_id!r} has an empty persona")

    raw_theme = data.get("theme") if isinstance(data.get("theme"), Mapping) else {}
    default_theme = CharacterTheme()
    gradient_raw = raw_theme.get("stage_gradient") if raw_theme else None
    gradient: tuple[str, ...] = default_theme.stage_gradient
    if isinstance(gradient_raw, (list, tuple)):
        colors = tuple(c.strip() for c in gradient_raw if isinstance(c, str) and _HEX_COLOR_RE.match(c.strip()))
        if colors:
            gradient = colors
    theme = CharacterTheme(
        primary=_valid_color(raw_theme.get("primary") if raw_theme else None, default_theme.primary),
        secondary=_valid_color(raw_theme.get("secondary") if raw_theme else None, default_theme.secondary),
        text=_valid_color(raw_theme.get("text") if raw_theme else None, default_theme.text),
        stage_gradient=gradient,
    )

    voice = str(data.get("kokoro_voice", DEFAULT_KOKORO_VOICE)).strip()
    if voice not in _known_voices():
        voice = DEFAULT_KOKORO_VOICE

    try:
        speed = float(data.get("kokoro_speed", 1.0))
    except (TypeError, ValueError):
        speed = 1.0
    speed = min(1.25, max(0.8, speed))

    moshi_voice = str(data.get("moshi_voice", "female")).strip().lower()
    if moshi_voice not in ("female", "male"):
        moshi_voice = "female"

    motion: dict[str, float] = {}
    raw_motion = data.get("motion")
    if isinstance(raw_motion, Mapping):
        for key, val in raw_motion.items():
            try:
                motion[str(key)] = float(val)
            except (TypeError, ValueError):
                continue

    default_emotion = str(data.get("default_emotion", "neutral")).strip().lower()
    if default_emotion not in EMOTIONS:
        default_emotion = "neutral"

    openers: dict[str, str] = {}
    raw_openers = data.get("openers")
    if isinstance(raw_openers, Mapping):
        openers = {str(k): str(v) for k, v in raw_openers.items() if str(v).strip()}

    live2d = live2d_config_from_dict(data.get("live2d"))
    sprite2d = sprite2d_config_from_dict(data.get("sprite2d"))
    renderer = str(data.get("renderer", DEFAULT_RENDERER) or "").strip().lower()
    if (
        renderer not in RENDERERS
        or (renderer == "live2d" and live2d is None)
        or (renderer == "sprite2d" and sprite2d is None)
    ):
        renderer = DEFAULT_RENDERER
    labels = dict(DEFAULT_RENDERER_LABELS)
    raw_labels = data.get("renderer_labels")
    if isinstance(raw_labels, Mapping):
        for key, val in raw_labels.items():
            if key in RENDERERS and isinstance(val, str) and val.strip():
                labels[key] = val.strip()[:24]

    display_name = str(data.get("display_name", "")).strip() or char_id
    return Character(
        id=char_id,
        display_name=display_name,
        name_en=str(data.get("name_en", "")).strip() or display_name,
        persona=persona,
        nickname=str(data.get("nickname", "")).strip(),
        tagline_zh=str(data.get("tagline_zh", "")).strip(),
        emoji=str(data.get("emoji", "")).strip(),
        theme=theme,
        kokoro_voice=voice,
        kokoro_speed=speed,
        moshi_voice=moshi_voice,
        vrm=str(data.get("vrm", "")).strip(),
        motion=motion,
        default_emotion=default_emotion,
        openers=openers,
        renderer=renderer,
        renderer_labels=labels,
        live2d=live2d,
        sprite2d=sprite2d,
    )


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise CharacterConfigError(f"{path.name}: top-level JSON must be an object")
    return data


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_characters(
    config_dir: str | Path = CHARACTERS_DIR,
    *,
    override_dir: str | Path | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Character]:
    """Load every ``*.json`` character, apply optional Drive overrides, never return empty.

    Broken files are skipped (reasons appended to ``warnings``). Override files may be
    partial: ``{"id": "sage", "kokoro_voice": "af_nova"}`` only changes the voice.
    Result order: the canonical four first, then any extra characters alphabetically.
    """
    notes = warnings if warnings is not None else []
    raw: dict[str, dict[str, Any]] = {}

    def _collect(directory: Path, *, merge: bool) -> None:
        if not directory.is_dir():
            return
        for path in sorted(directory.glob("*.json")):
            try:
                data = _read_json(path)
            except (OSError, ValueError) as exc:
                notes.append(f"跳过角色配置 {path}: {exc}")
                continue
            char_id = str(data.get("id") or path.stem).strip().lower()
            data["id"] = char_id
            if merge and char_id in raw:
                raw[char_id] = _deep_merge(raw[char_id], data)
            else:
                raw[char_id] = data

    _collect(Path(config_dir), merge=False)
    if override_dir is not None:
        _collect(Path(override_dir), merge=True)

    characters: dict[str, Character] = {}
    for char_id, data in raw.items():
        try:
            characters[char_id] = character_from_dict(data)
        except CharacterConfigError as exc:
            notes.append(f"角色 {char_id} 配置无效，已忽略：{exc}")

    if not characters:
        notes.append("未找到可用角色配置，使用内置 小枫兜底。")
        characters[FALLBACK_CHARACTER.id] = FALLBACK_CHARACTER

    ordered_ids = [cid for cid in CHARACTER_ORDER if cid in characters]
    ordered_ids += sorted(cid for cid in characters if cid not in CHARACTER_ORDER)
    return {cid: characters[cid] for cid in ordered_ids}


def get_character(characters: Mapping[str, Character], character_id: str | None) -> Character:
    """Look up a character, falling back to 小枫, then to the first available one."""
    key = (character_id or "").strip().lower()
    if key in characters:
        return characters[key]
    if DEFAULT_CHARACTER_ID in characters:
        return characters[DEFAULT_CHARACTER_ID]
    if characters:
        return next(iter(characters.values()))
    return FALLBACK_CHARACTER


@dataclass(frozen=True)
class VrmResolution:
    """Where a character's VRM comes from: ``drive`` (user model), ``config`` or ``placeholder``."""

    path: Path
    source: str

    @property
    def is_placeholder(self) -> bool:
        return self.source == "placeholder"


def _is_usable_vrm(path: Path) -> bool:
    try:
        return path.is_file() and path.suffix.lower() == ".vrm" and path.stat().st_size > 0
    except OSError:
        return False


def resolve_vrm_path(
    character: Character,
    *,
    storage_root: str | Path | None = None,
    web_dir: str | Path = WEB_DIR,
    placeholder: str | Path = PLACEHOLDER_VRM,
) -> VrmResolution:
    """Pick the VRM file for ``character``.

    Priority:
      1. ``<storage_root>/avatars/<id>.vrm`` (user's own model on Google Drive)
      2. the ``vrm`` field of the character config: absolute path, or relative to
         ``<storage_root>`` and then to ``oral_coach/web/``
      3. the bundled placeholder model shared by all characters
    """
    candidates: list[tuple[Path, str]] = []
    root = Path(storage_root).expanduser() if storage_root else None
    if root is not None:
        candidates.append((root / "avatars" / f"{character.id}.vrm", "drive"))

    if character.vrm:
        configured = Path(character.vrm).expanduser()
        if configured.is_absolute():
            candidates.append((configured, "config"))
        else:
            if root is not None:
                candidates.append((root / configured, "drive"))
            candidates.append((Path(web_dir) / configured, "config"))

    for path, source in candidates:
        if _is_usable_vrm(path):
            return VrmResolution(path=path, source=source)
    return VrmResolution(path=Path(placeholder), source="placeholder")


@dataclass(frozen=True)
class Live2DResolution:
    """A usable ``*.model3.json`` (``source``: ``drive`` | ``config``) or ``None``."""

    model_json: Path | None
    source: str
    reason: str = ""

    @property
    def available(self) -> bool:
        return self.model_json is not None

    @property
    def base_dir(self) -> Path | None:
        return self.model_json.parent if self.model_json is not None else None


def _usable_model3(path: Path) -> bool:
    """A model3.json that parses and whose referenced moc3 file exists."""
    try:
        if not path.is_file():
            return False
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        moc = data.get("FileReferences", {}).get("Moc")
        return isinstance(moc, str) and bool(moc) and (path.parent / moc).is_file()
    except (OSError, ValueError, AttributeError):
        return False


def _find_model3(directory: Path, model_file: str = "") -> Path | None:
    if not directory.is_dir():
        return None
    if model_file:
        cand = directory / model_file
        return cand if _usable_model3(cand) else None
    found = sorted(directory.glob("*.model3.json")) + sorted(directory.glob("*/*.model3.json"))
    for cand in found:
        if _usable_model3(cand):
            return cand
    return None


def resolve_live2d_model(
    character: Character,
    *,
    storage_root: str | Path | None = None,
    web_dir: str | Path = WEB_DIR,
) -> Live2DResolution:
    """Find the Live2D model for ``character``.

    Priority: the configured ``live2d.model_dir`` (absolute; else relative to the storage
    root, then to ``oral_coach/web/``), then the convention ``<root>/avatars/<id>_live2d/``.
    """
    cfg = character.live2d
    if cfg is None:
        return Live2DResolution(None, "missing", "该角色没有配置 Live2D 模型")
    root = Path(storage_root).expanduser() if storage_root else None
    candidates: list[tuple[Path, str]] = []
    if cfg.model_dir:
        configured = Path(cfg.model_dir).expanduser()
        if configured.is_absolute():
            candidates.append((configured, "config"))
        else:
            if root is not None:
                candidates.append((root / configured, "drive"))
            candidates.append((Path(web_dir) / configured, "config"))
    if root is not None:
        candidates.append((root / "avatars" / f"{character.id}_live2d", "drive"))
    seen: set[Path] = set()
    for directory, source in candidates:
        if directory in seen:
            continue
        seen.add(directory)
        found = _find_model3(directory, cfg.model_file)
        if found is not None:
            return Live2DResolution(found, source)
    where = cfg.model_dir or f"avatars/{character.id}_live2d"
    return Live2DResolution(None, "missing", f"没有找到 Live2D 模型（{where}/*.model3.json）")


__all__ = [
    "CHARACTERS_DIR",
    "CHARACTER_ORDER",
    "Character",
    "CharacterConfigError",
    "CharacterTheme",
    "DEFAULT_CHARACTER_ID",
    "FALLBACK_CHARACTER",
    "LIVE2D_EMOTION_KEYS",
    "LIVE2D_MOBILE_TEXTURE_DIR",
    "Live2DConfig",
    "Live2DResolution",
    "RENDERERS",
    "SPRITE2D_SPEAK_MODES",
    "Sprite2DConfig",
    "PLACEHOLDER_VRM",
    "VrmResolution",
    "WEB_DIR",
    "character_from_dict",
    "get_character",
    "live2d_config_from_dict",
    "load_characters",
    "resolve_live2d_model",
    "sprite2d_config_from_dict",
    "resolve_vrm_path",
]
