"""Regenerate the tiny fake sprite2d pack used by tests and the Playwright smoke test.

    python tests/fixtures/sprite2d/make_fixture.py

Every frame is a 120×200 transparent PNG: a blue body, a skin-coloured face inside
face_box, and solid colour codes so a test can tell frames apart by sampling pixels:
eye band (eye_box) = black when blinking closed / grey half; mouth ellipse (mouth_box)
= red "a", green "i", blue "o", dark red "half"; each expression tints the whole face.
"""

from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent / "testpack"
W, H = 120, 200
FACE = (30, 30, 60, 50)  # x, y, w, h
EYES = (34, 36, 52, 14)
MOUTH = (50, 62, 20, 12)
SKIN = (246, 214, 190, 255)
EXPR_COLORS = {
    "happy": (255, 220, 60, 255),
    "thinking": (80, 220, 230, 255),
    "speechless": (150, 150, 150, 255),
    "surprised": (255, 140, 0, 255),
    "sad": (40, 60, 140, 255),
    "angry": (200, 30, 60, 255),
    "embarrassed": (255, 150, 200, 255),
}
MOUTH_COLORS = {"half": (140, 30, 30, 255), "a": (255, 0, 0, 255), "i": (0, 170, 0, 255), "o": (0, 0, 255, 255)}
BLINK_COLORS = {"half": (110, 110, 110, 255), "closed": (0, 0, 0, 255)}


def frame(face=SKIN, eyes=None, mouth=None, star=True) -> Image.Image:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((20, 20, 100, 190), radius=18, fill=(60, 110, 230, 255))  # body
    x, y, w, h = FACE
    d.rectangle((x, y, x + w - 1, y + h - 1), fill=face)
    if eyes:
        ex, ey, ew, eh = EYES
        d.rectangle((ex, ey, ex + ew - 1, ey + eh - 1), fill=eyes)
    if mouth:
        mx, my, mw, mh = MOUTH
        d.ellipse((mx, my, mx + mw - 1, my + mh - 1), fill=mouth)
    if star:
        d.rectangle((4, 8, 15, 19), fill=(255, 230, 0, 255))  # floating part
    return img


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "parts").mkdir(exist_ok=True)
    frame().save(OUT / "base.png")
    frame(star=False).save(OUT / "parts" / "base_without_parts.png")
    star = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(star).rectangle((4, 8, 15, 19), fill=(255, 230, 0, 255))
    star.save(OUT / "parts" / "star.png")
    for k, c in BLINK_COLORS.items():
        frame(eyes=c).save(OUT / f"blink_{k}.png")
    for k, c in MOUTH_COLORS.items():
        frame(mouth=c).save(OUT / f"mouth_{k}.png")
    for k, c in EXPR_COLORS.items():
        frame(face=c).save(OUT / f"expr_{k}.png")
    box = lambda b: {"x": b[0], "y": b[1], "width": b[2], "height": b[3]}  # noqa: E731
    manifest = {
        "version": 1,
        "id": "testpack",
        "display_name": "Test",
        "name_en": "Test-chan",
        "format": "png",
        "canvas": {"width": W, "height": H},
        "anchor": {"x": 0.5, "y": 0.95},
        "face_box": box(FACE),
        "eye_box": box(EYES),
        "mouth_box": box(MOUTH),
        "theme": {"primary": "#3C6EE6"},
        "attribution": {"artist": "oral-coach tests", "license": "CC0-1.0", "notes": "generated solid-colour fixture"},
        "base": "base.png",
        "blink": {k: f"blink_{k}.png" for k in BLINK_COLORS},
        "mouth": {k: f"mouth_{k}.png" for k in MOUTH_COLORS},
        "expressions": {k: f"expr_{k}.png" for k in EXPR_COLORS},
        "expression_capabilities": {
            k: {"has_blink": False, "has_mouth": False, "fallback_mouth_to_base": True, "allow_base_blink": k != "happy"}
            for k in EXPR_COLORS
        },
        "parts": {
            "base_without_parts": "parts/base_without_parts.png",
            "items": [
                {"id": "star", "file": "parts/star.png", "pivot": [10, 14], "z_index": 1, "sway_deg": 8, "bob_px": 3, "period_s": 2.5}
            ],
        },
    }
    (OUT / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
