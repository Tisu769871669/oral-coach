"""2D chibi sprite packs (``sprite2d`` renderer) for 小枫 / 阿青 / 小鸢.

A pack is a directory ``<storage root>/avatars2d/<id>/`` (Google Drive; never committed)
with a ``manifest.json`` plus same-sized, pixel-aligned, transparent PNG / WebP frames::

    {
      "version": 1, "id": "maple", "format": "webp",
      "canvas": {"width": 900, "height": 1600},
      "anchor": {"x": 0.5, "y": 0.884},                 # feet centre, normalised
      "face_box": {"x": 310, "y": 445, "width": 290, "height": 225},
      "eye_box": {...}, "mouth_box": {...},              # optional, used for overlays
      "attribution": {...},                              # required (licence / credits)
      "base": "base.webp",
      "blink": {"half": "...", "closed": "..."},
      "mouth": {"half": "...", "a": "...", "i": "...", "o": "..."},
      "expressions": {"happy": "expr_happy.webp", ...},  # or {"image": ..., "blink": {...}, "mouth": {...}}
      "expression_capabilities": {"happy": {"has_blink": false, "has_mouth": false,
                                            "fallback_mouth_to_base": true, "allow_base_blink": false}},
      "parts": {"base_without_parts": "...", "items": [{"id", "file", "pivot": [x, y], ...}]}
    }

Everything here is stdlib-only: image sizes are read from the PNG / WebP headers so the
validation can tell exactly which frame does not match the manifest canvas.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

SPRITE_EXPRESSIONS: tuple[str, ...] = (
    "happy",
    "thinking",
    "speechless",
    "surprised",
    "sad",
    "angry",
    "embarrassed",
)
BLINK_KEYS: tuple[str, ...] = ("half", "closed")
MOUTH_KEYS: tuple[str, ...] = ("half", "a", "i", "o")
IMAGE_SUFFIXES: dict[str, str] = {".png": "png", ".webp": "webp"}
SPRITE_MEDIA_TYPES: dict[str, str] = {
    ".json": "application/json",
    ".png": "image/png",
    ".webp": "image/webp",
}
MANIFEST_NAME = "manifest.json"
_MAX_PACK_BYTES_WARN = 12 * 1024 * 1024
_CAPABILITY_FLAGS = ("has_blink", "has_mouth", "fallback_mouth_to_base", "allow_base_blink")


# ------------------------------------------------------------------ image headers


def image_size(path: str | Path) -> tuple[int, int] | None:
    """(width, height) from a PNG or WebP header, ``None`` if unreadable/unknown."""
    try:
        with Path(path).open("rb") as handle:
            head = handle.read(40)
    except OSError:
        return None
    if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
        return struct.unpack(">II", head[16:24])
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        chunk = head[12:16]
        if chunk == b"VP8 " and len(head) >= 30:
            w, h = struct.unpack("<HH", head[26:30])
            return w & 0x3FFF, h & 0x3FFF
        if chunk == b"VP8L" and len(head) >= 25:
            bits = struct.unpack("<I", head[21:25])[0]
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if chunk == b"VP8X" and len(head) >= 30:
            w = int.from_bytes(head[24:27], "little") + 1
            h = int.from_bytes(head[27:30], "little") + 1
            return w, h
    return None


# --------------------------------------------------------------------- validation


@dataclass
class ManifestCheck:
    """Result of :func:`validate_pack`: a normalised manifest (if usable) + messages."""

    pack_dir: Path
    manifest: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    total_bytes: int = 0

    @property
    def ok(self) -> bool:
        return self.manifest is not None and not self.errors


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value


def _box(raw: Any, name: str, canvas: tuple[int, int] | None, errors: list[str]) -> dict[str, int] | None:
    if not isinstance(raw, Mapping):
        errors.append(f"{name} 缺失或不是对象（需要 x / y / width / height）")
        return None
    keys = ("x", "y", "width", "height")
    if not all(_is_num(raw.get(k)) for k in keys):
        errors.append(f"{name} 需要数字字段 x / y / width / height，实际是 {dict(raw)}")
        return None
    box = {k: int(round(raw[k])) for k in keys}
    if box["width"] <= 0 or box["height"] <= 0:
        errors.append(f"{name} 宽高必须为正数：{box}")
        return None
    if canvas is not None:
        cw, ch = canvas
        if box["x"] < 0 or box["y"] < 0 or box["x"] + box["width"] > cw or box["y"] + box["height"] > ch:
            errors.append(f"{name} {box} 超出画布 {cw}×{ch}")
            return None
    return box


def _rel_file(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    rel = value.strip().replace("\\", "/")
    if rel.startswith("/") or ".." in rel.split("/") or ":" in rel:
        return None
    return rel


def validate_pack(pack_dir: str | Path, *, expected_id: str | None = None, check_images: bool = True) -> ManifestCheck:
    """Parse and validate ``<pack_dir>/manifest.json``; report every problem precisely."""
    pack = Path(pack_dir)
    check = ManifestCheck(pack_dir=pack)
    errors, warnings = check.errors, check.warnings
    manifest_path = pack / MANIFEST_NAME
    if not manifest_path.is_file():
        errors.append(f"缺少 {MANIFEST_NAME}（{pack}）")
        return check
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        errors.append(f"{MANIFEST_NAME} 不是合法 JSON：{exc}")
        return check
    if not isinstance(raw, Mapping):
        errors.append(f"{MANIFEST_NAME} 顶层必须是对象")
        return check

    out: dict[str, Any] = {}
    # -- scalar fields
    version = raw.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        errors.append(f"version 缺失或不是正整数（实际：{version!r}）")
    else:
        out["version"] = version
        if version > 1:
            warnings.append(f"manifest version {version} 比本前端认识的 1 新，按 v1 字段读取")
    pack_id = raw.get("id")
    if not isinstance(pack_id, str) or not pack_id.strip():
        errors.append("id 缺失")
    else:
        out["id"] = pack_id.strip()
        if expected_id and out["id"] != expected_id:
            warnings.append(f"manifest id 是 {out['id']!r}，但放在角色 {expected_id!r} 的目录里")
    fmt = raw.get("format")
    if fmt is not None:
        if fmt not in ("webp", "png"):
            errors.append(f"format 只能是 webp 或 png（实际：{fmt!r}）")
        else:
            out["format"] = fmt
    for key in ("display_name", "name_en"):
        if isinstance(raw.get(key), str):
            out[key] = raw[key]

    canvas_raw = raw.get("canvas")
    canvas: tuple[int, int] | None = None
    if isinstance(canvas_raw, Mapping) and _is_num(canvas_raw.get("width")) and _is_num(canvas_raw.get("height")):
        cw, ch = int(canvas_raw["width"]), int(canvas_raw["height"])
        if cw > 0 and ch > 0:
            canvas = (cw, ch)
            out["canvas"] = {"width": cw, "height": ch}
    if canvas is None:
        errors.append(f"canvas 缺失或宽高无效（需要正整数 width / height，实际：{canvas_raw!r}）")

    anchor = raw.get("anchor")
    if isinstance(anchor, Mapping) and _is_num(anchor.get("x")) and _is_num(anchor.get("y")) and 0 <= anchor["x"] <= 1 and 0 <= anchor["y"] <= 1:
        out["anchor"] = {"x": float(anchor["x"]), "y": float(anchor["y"])}
    else:
        errors.append(f"anchor 缺失或不在 0–1 之间（脚底中心的归一化坐标，实际：{anchor!r}）")

    face = _box(raw.get("face_box"), "face_box", canvas, errors)
    if face:
        out["face_box"] = face
    for opt in ("eye_box", "mouth_box"):
        if raw.get(opt) is not None:
            box = _box(raw.get(opt), opt, canvas, errors)
            if box:
                out[opt] = box

    attribution = raw.get("attribution")
    if not isinstance(attribution, Mapping) or not attribution:
        errors.append("attribution 缺失（素材署名 / 许可信息是必填项）")
    else:
        out["attribution"] = {k: v for k, v in attribution.items() if isinstance(v, (str, bool, int, float))}

    theme = raw.get("theme")
    if isinstance(theme, Mapping):
        out["theme"] = {k: v for k, v in theme.items() if isinstance(v, (str, list))}

    # -- files
    files: list[str] = []

    def want_file(value: Any, label: str, *, required: bool = True) -> str | None:
        rel = _rel_file(value)
        if rel is None:
            if required or value is not None:
                errors.append(f"{label} 缺失或路径无效（{value!r}）")
            return None
        files.append(rel)
        return rel

    out["base"] = want_file(raw.get("base"), "base")

    def frame_set(raw_set: Any, keys: tuple[str, ...], label: str, *, required: bool) -> dict[str, str] | None:
        if raw_set is None and not required:
            return None
        if not isinstance(raw_set, Mapping):
            errors.append(f"{label} 缺失或不是对象（需要 {' / '.join(keys)}）")
            return None
        missing = [k for k in keys if k not in raw_set]
        if missing:
            errors.append(f"{label} 缺少 {' / '.join(missing)}")
        got = {}
        for k in keys:
            if k in raw_set:
                rel = want_file(raw_set[k], f"{label}.{k}")
                if rel:
                    got[k] = rel
        return got

    out["blink"] = frame_set(raw.get("blink"), BLINK_KEYS, "blink", required=True) or {}
    out["mouth"] = frame_set(raw.get("mouth"), MOUTH_KEYS, "mouth", required=True) or {}

    expressions_raw = raw.get("expressions")
    expressions: dict[str, dict[str, Any]] = {}
    if not isinstance(expressions_raw, Mapping):
        errors.append("expressions 缺失或不是对象")
    else:
        for name, value in expressions_raw.items():
            if name not in SPRITE_EXPRESSIONS:
                warnings.append(f"未知表情 {name!r} 已忽略（认识的有：{' / '.join(SPRITE_EXPRESSIONS)}）")
                continue
            if isinstance(value, Mapping):
                image = want_file(value.get("image"), f"expressions.{name}.image")
                entry: dict[str, Any] = {"image": image} if image else {}
                sub_blink = frame_set(value.get("blink"), BLINK_KEYS, f"expressions.{name}.blink", required=False)
                sub_mouth = frame_set(value.get("mouth"), MOUTH_KEYS, f"expressions.{name}.mouth", required=False)
                if sub_blink:
                    entry["blink"] = sub_blink
                if sub_mouth:
                    entry["mouth"] = sub_mouth
            else:
                image = want_file(value, f"expressions.{name}")
                entry = {"image": image} if image else {}
            if entry.get("image"):
                expressions[name] = entry
        missing = [n for n in SPRITE_EXPRESSIONS if n not in expressions]
        if missing:
            warnings.append(f"缺少表情 {' / '.join(missing)}，这些情绪会回到中性脸")
    out["expressions"] = expressions

    caps_raw = raw.get("expression_capabilities")
    caps: dict[str, dict[str, bool]] = {}
    if caps_raw is not None and not isinstance(caps_raw, Mapping):
        errors.append("expression_capabilities 必须是对象")
    elif isinstance(caps_raw, Mapping):
        for name, cap in caps_raw.items():
            if name not in expressions or not isinstance(cap, Mapping):
                continue
            flags = {}
            for flag in _CAPABILITY_FLAGS:
                if flag in cap:
                    if isinstance(cap[flag], bool):
                        flags[flag] = cap[flag]
                    else:
                        errors.append(f"expression_capabilities.{name}.{flag} 必须是 true / false")
            caps[name] = flags
    for name, entry in expressions.items():
        flags = caps.setdefault(name, {})
        flags.setdefault("has_blink", "blink" in entry)
        flags.setdefault("has_mouth", "mouth" in entry)
        flags.setdefault("fallback_mouth_to_base", True)
        flags.setdefault("allow_base_blink", True)
        if flags["has_blink"] and "blink" not in entry:
            errors.append(f"expression_capabilities.{name}.has_blink 为 true，但 expressions.{name} 没有 blink 子集")
        if flags["has_mouth"] and "mouth" not in entry:
            errors.append(f"expression_capabilities.{name}.has_mouth 为 true，但 expressions.{name} 没有 mouth 子集")
    out["expression_capabilities"] = caps

    parts_raw = raw.get("parts")
    if parts_raw is not None:
        if not isinstance(parts_raw, Mapping):
            errors.append("parts 必须是对象")
        else:
            parts: dict[str, Any] = {"items": []}
            base_wo = want_file(parts_raw.get("base_without_parts"), "parts.base_without_parts")
            if base_wo:
                parts["base_without_parts"] = base_wo
            items = parts_raw.get("items")
            if not isinstance(items, list):
                errors.append("parts.items 必须是数组")
                items = []
            for i, item in enumerate(items):
                label = f"parts.items[{i}]"
                if not isinstance(item, Mapping):
                    errors.append(f"{label} 不是对象")
                    continue
                rel = want_file(item.get("file"), f"{label}.file")
                pivot = item.get("pivot")
                if not (isinstance(pivot, (list, tuple)) and len(pivot) == 2 and all(_is_num(v) for v in pivot)):
                    errors.append(f"{label}.pivot 需要 [x, y]（实际：{pivot!r}）")
                    continue
                if canvas and not (0 <= pivot[0] <= canvas[0] and 0 <= pivot[1] <= canvas[1]):
                    errors.append(f"{label}.pivot {list(pivot)} 超出画布 {canvas[0]}×{canvas[1]}")
                    continue
                entry = {
                    "id": str(item.get("id") or f"part{i}"),
                    "file": rel,
                    "pivot": [float(pivot[0]), float(pivot[1])],
                    "z_index": int(item["z_index"]) if _is_num(item.get("z_index")) else 0,
                    "sway_deg": float(item["sway_deg"]) if _is_num(item.get("sway_deg")) else 4.0,
                    "bob_px": float(item["bob_px"]) if _is_num(item.get("bob_px")) else 5.0,
                    "period_s": float(item["period_s"]) if _is_num(item.get("period_s")) and item["period_s"] > 0 else 3.2,
                }
                if rel:
                    parts["items"].append(entry)
            if base_wo and parts["items"]:
                out["parts"] = parts
            elif parts_raw.get("items"):
                warnings.append("parts 不完整（需要 base_without_parts 和至少一个部件），已忽略摆动部件")

    # -- files on disk: present, inside the pack, right format, same canvas
    seen: set[str] = set()
    root = pack.resolve()
    for rel in files:
        if rel in seen:
            continue
        seen.add(rel)
        path = (pack / rel).resolve()
        if root not in path.parents:
            errors.append(f"{rel}: 路径跑出了素材包目录")
            continue
        suffix = path.suffix.lower()
        if suffix not in IMAGE_SUFFIXES:
            errors.append(f"{rel}: 只支持 PNG / WebP")
            continue
        if fmt in ("webp", "png") and IMAGE_SUFFIXES[suffix] != fmt:
            warnings.append(f"{rel}: 扩展名和 format={fmt} 不一致")
        if not path.is_file() or path.stat().st_size == 0:
            errors.append(f"{rel}: 文件不存在或为空")
            continue
        check.total_bytes += path.stat().st_size
        if check_images and canvas is not None:
            size = image_size(path)
            if size is None:
                errors.append(f"{rel}: 读不出图片尺寸（不是有效的 PNG / WebP）")
            elif size != canvas:
                errors.append(f"{rel}: 画布尺寸不一致——图片是 {size[0]}×{size[1]}，manifest canvas 是 {canvas[0]}×{canvas[1]}")
    check.files = sorted(seen)
    if check.total_bytes > _MAX_PACK_BYTES_WARN:
        warnings.append(f"素材包共 {check.total_bytes / 1048576:.1f} MB，手机经 share 链接加载会比较慢")
    check.manifest = out if not errors else None
    return check


# --------------------------------------------------------------------- resolution


@dataclass
class Sprite2DResolution:
    """Which pack directory a character uses (``source``: drive | config | missing)."""

    pack_dir: Path | None
    source: str
    check: ManifestCheck | None = None
    reason: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return self.check is not None and self.check.ok


def resolve_sprite2d_pack(
    character_id: str,
    pack_dir: str = "",
    *,
    storage_root: str | Path | None = None,
    web_dir: str | Path | None = None,
) -> Sprite2DResolution:
    """Drive first (``<root>/avatars2d/<id>/``), then the configured ``pack_dir``.

    ``pack_dir`` may be absolute, relative to the storage root, or relative to
    ``oral_coach/web/`` (same rules as the Live2D model directory). An invalid pack is
    skipped in favour of the next valid one; its problems are kept in ``notes``.
    """
    root = Path(storage_root).expanduser() if storage_root else None
    candidates: list[tuple[Path, str]] = []
    if root is not None:
        candidates.append((root / "avatars2d" / character_id, "drive"))
    if pack_dir:
        configured = Path(pack_dir).expanduser()
        if configured.is_absolute():
            candidates.append((configured, "config"))
        else:
            if root is not None:
                candidates.append((root / configured, "drive"))
            if web_dir is not None:
                candidates.append((Path(web_dir) / configured, "config"))
    first_bad: Sprite2DResolution | None = None
    notes: list[str] = []
    seen: set[Path] = set()
    for directory, source in candidates:
        if directory in seen or not (directory / MANIFEST_NAME).is_file():
            seen.add(directory)
            continue
        seen.add(directory)
        check = validate_pack(directory, expected_id=character_id)
        if check.ok:
            return Sprite2DResolution(directory, source, check, notes=notes)
        notes.append(f"{directory}: " + "；".join(check.errors[:4]))
        if first_bad is None:
            first_bad = Sprite2DResolution(directory, source, check, reason="素材包校验失败：" + "；".join(check.errors[:3]))
    if first_bad is not None:
        first_bad.notes = notes
        return first_bad
    where = f"avatars2d/{character_id}/{MANIFEST_NAME}"
    return Sprite2DResolution(None, "missing", None, reason=f"没有找到 2D 立绘素材包（Drive 的 oral-coach/{where}）")


def public_manifest(check: ManifestCheck, url_prefix: str) -> dict[str, Any]:
    """The validated manifest with every file turned into a URL under ``url_prefix``."""
    from urllib.parse import quote

    if not check.ok or check.manifest is None:
        return {}
    m = json.loads(json.dumps(check.manifest))

    def url(rel: str | None) -> str | None:
        return f"{url_prefix}/{quote(rel)}" if rel else None

    m["base"] = url(m["base"])
    m["blink"] = {k: url(v) for k, v in m["blink"].items()}
    m["mouth"] = {k: url(v) for k, v in m["mouth"].items()}
    for entry in m["expressions"].values():
        entry["image"] = url(entry["image"])
        for sub in ("blink", "mouth"):
            if sub in entry:
                entry[sub] = {k: url(v) for k, v in entry[sub].items()}
    if "parts" in m:
        m["parts"]["base_without_parts"] = url(m["parts"]["base_without_parts"])
        for item in m["parts"]["items"]:
            item["file"] = url(item["file"])
    m["total_bytes"] = check.total_bytes
    return m


def attribution_text(attribution: Mapping[str, Any] | None) -> str:
    """One-line credit for the page footer, e.g. ``立绘：画师名 · 原设计：设计者 · 许可``."""
    if not attribution:
        return ""
    bits = []
    if attribution.get("artist"):
        bits.append(f"立绘：{attribution['artist']}")
    if attribution.get("original_design"):
        bits.append(f"原设计：{attribution['original_design']}")
    if attribution.get("license"):
        bits.append(str(attribution["license"]))
    return " · ".join(bits)


__all__ = [
    "BLINK_KEYS",
    "IMAGE_SUFFIXES",
    "MANIFEST_NAME",
    "MOUTH_KEYS",
    "ManifestCheck",
    "SPRITE_EXPRESSIONS",
    "SPRITE_MEDIA_TYPES",
    "Sprite2DResolution",
    "attribution_text",
    "image_size",
    "public_manifest",
    "resolve_sprite2d_pack",
    "validate_pack",
]
