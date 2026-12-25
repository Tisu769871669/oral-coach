"""Characters (from ``oral_coach/characters/*.json``), scenarios, levels, modes."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

CHARACTER_ORDER = ("maple", "sage", "iris", "tide")
PUBLIC_CHARACTER_KEYS = ("id", "display_name", "name_en", "nickname", "tagline_zh", "emoji", "theme", "renderer",
                         "renderer_labels", "motion", "default_emotion")
SCENARIOS: list[dict[str, Any]] = [
    {"key": "free_talk", "icon": "coffee", "title": "日常闲聊", "en": "Free Talk", "sub": "爱好、日常、周末计划", "timed": False, "is_new": False},
    {"key": "ielts", "icon": "exam", "title": "雅思口语模考", "en": "IELTS Speaking", "sub": "Part 1 / 2 / 3 · 计时 · band 估分", "timed": True, "is_new": True},
    {"key": "tech_interview", "icon": "briefcase", "title": "求职面试", "en": "Job Interview", "sub": "技术面 + STAR 行为面试", "timed": False, "is_new": True},
    {"key": "academic_defense", "icon": "cap", "title": "学术答辩", "en": "Thesis Defense", "sub": "陈述研究、回应质疑", "timed": False, "is_new": True},
    {"key": "conference", "icon": "podium", "title": "学术会议", "en": "Conference Q&A", "sub": "报告后提问、茶歇社交", "timed": False, "is_new": True},
    {"key": "work_standup", "icon": "standup", "title": "职场站会", "en": "Work Standup", "sub": "进度、阻塞、优先级", "timed": False, "is_new": False},
    {"key": "travel_daily", "icon": "plane", "title": "旅行与生活", "en": "Travel & Daily Life", "sub": "点餐、酒店、问路", "timed": False, "is_new": False},
    {"key": "small_talk", "icon": "people", "title": "社交破冰", "en": "Small Talk", "sub": "活动、咖啡厅闲聊", "timed": False, "is_new": False},
    {"key": "custom", "icon": "wand", "title": "自定义场景", "en": "Custom", "sub": "一句话描述你想练的", "timed": False, "is_new": True},
]
SCENARIO_KEYS = tuple(s["key"] for s in SCENARIOS)
LEVELS = [
    {"key": "A2", "hint": "简单句、慢一点、多给提示"},
    {"key": "B1", "hint": "日常话题流畅交流"},
    {"key": "B2", "hint": "观点表达、自然追问"},
    {"key": "C1", "hint": "地道习语、快速反应"},
]
LEVEL_KEYS = tuple(x["key"] for x in LEVELS)
MODES = [{"key": "coach", "title": "Coach 分段", "hint": "你说一段、她回一段，可以打断"},
         {"key": "duplex", "title": "Duplex 全双工", "hint": "像真人电话一样随时插话"}]


class Characters:
    def __init__(self, repo_dir: Path) -> None:
        self.dir = repo_dir / "oral_coach" / "characters"
        self._cache: tuple[float, list[dict[str, Any]]] | None = None
        self._lock = threading.Lock()

    def all(self) -> list[dict[str, Any]]:
        files = sorted(self.dir.glob("*.json")) if self.dir.is_dir() else []
        stamp = max((f.stat().st_mtime for f in files), default=0.0)
        with self._lock:
            if self._cache and self._cache[0] == stamp:
                return self._cache[1]
            chars = []
            for f in files:
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and isinstance(data.get("id"), str):
                    chars.append(data)
            order = {cid: i for i, cid in enumerate(CHARACTER_ORDER)}
            chars.sort(key=lambda c: (order.get(c["id"], 99), c["id"]))
            self._cache = (stamp, chars)
            return chars

    def get(self, cid: str) -> dict[str, Any] | None:
        return next((c for c in self.all() if c["id"] == cid), None)

    def ids(self) -> list[str]:
        return [c["id"] for c in self.all()]


def renderer_config(char: dict[str, Any]) -> dict[str, Any]:
    if char.get("renderer") == "live2d" and isinstance(char.get("live2d"), dict):
        return {k: v for k, v in char["live2d"].items() if k != "model_dir"}
    if isinstance(char.get("sprite2d"), dict):
        return {k: v for k, v in char["sprite2d"].items() if k != "pack_dir"}
    return {}


def avatar_source(char: dict[str, Any]) -> str | None:
    """Path under the Drive oral-coach root of this character's avatar files."""
    if char.get("renderer") == "live2d" and isinstance(char.get("live2d"), dict):
        return char["live2d"].get("model_dir")
    if isinstance(char.get("sprite2d"), dict):
        return char["sprite2d"].get("pack_dir") or f"avatars2d/{char['id']}"
    return None


def public_character(char: dict[str, Any], avatar: dict[str, Any]) -> dict[str, Any]:
    out = {k: char.get(k) for k in PUBLIC_CHARACTER_KEYS if k in char}
    out["renderer_config"] = renderer_config(char)
    out["avatar"] = avatar
    return out
