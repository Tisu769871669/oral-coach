"""Practice session models and persistent Markdown report storage."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from oral_coach.paths import StoragePaths

SpeakerRole = Literal["user", "assistant"]
SessionMode = Literal["coach", "duplex"]


@dataclass
class Turn:
    """Single spoken utterance in a practice session."""

    role: SpeakerRole
    text: str
    timestamp: datetime = field(default_factory=datetime.now)
    audio_seconds: float | None = None

    def format_line(self) -> str:
        stamp = self.timestamp.strftime("%H:%M:%S")
        speaker = "You" if self.role == "user" else "Coach"
        return f"[{stamp}] **{speaker}**: {self.text.strip()}"


@dataclass
class ErrorItem:
    """A single language correction item captured during or after the session."""

    original: str
    natural: str
    category: str
    explanation_zh: str
    turn_index: int | None = None


@dataclass
class ReviewReport:
    """Structured post-session English speaking review."""

    session_id: str
    mode: SessionMode
    scenario_label: str
    created_at: datetime
    gpu_summary: str
    model_summary: str
    turns: list[Turn]
    overall_summary_zh: str
    corrections: list[ErrorItem]
    category_counts: dict[str, int]
    next_practice_tips: list[str]
    markdown: str
    saved_path: Path | None = None


@dataclass
class PracticeSession:
    """In-memory state for an ongoing Coach or Duplex speaking session."""

    mode: SessionMode = "coach"
    scenario_key: str = "free_talk"
    scenario_label: str = "日常自由闲聊 (Free Talk)"
    started_at: datetime = field(default_factory=datetime.now)
    turns: list[Turn] = field(default_factory=list)
    silent_notes: list[ErrorItem] = field(default_factory=list)
    gpu_summary: str = ""
    model_summary: str = ""
    # v4: per-sentence pronunciation/fluency results (oral_coach.assess JSON), in order.
    assessments: list[dict] = field(default_factory=list)

    @property
    def session_id(self) -> str:
        return f"{self.started_at.strftime('%Y-%m-%d_%H-%M-%S')}_{self.mode}"

    def add_turn(
        self,
        role: SpeakerRole,
        text: str,
        *,
        timestamp: datetime | None = None,
        audio_seconds: float | None = None,
    ) -> Turn:
        cleaned = " ".join(text.strip().split())
        turn = Turn(
            role=role,
            text=cleaned,
            timestamp=timestamp or datetime.now(),
            audio_seconds=audio_seconds,
        )
        self.turns.append(turn)
        return turn

    def add_silent_note(self, item: ErrorItem) -> None:
        self.silent_notes.append(item)

    def user_word_count(self) -> int:
        return sum(len(t.text.split()) for t in self.turns if t.role == "user")

    def user_turn_count(self) -> int:
        return sum(1 for t in self.turns if t.role == "user")

    def format_plain_transcript(self) -> str:
        lines: list[str] = []
        for idx, turn in enumerate(self.turns, start=1):
            role_label = "USER" if turn.role == "user" else "COACH"
            lines.append(f"{idx}. [{turn.timestamp.strftime('%H:%M:%S')}] {role_label}: {turn.text}")
        return "\n".join(lines)

    def to_chat_messages(self, system_prompt: str, max_history_turns: int = 16) -> list[dict[str, str]]:
        """Convert recent turns into OpenAI/llama.cpp chat messages."""
        messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        for turn in self.turns[-max_history_turns:]:
            messages.append({"role": turn.role, "content": turn.text})
        return messages


def save_review_markdown(
    report: ReviewReport,
    paths: StoragePaths,
    *,
    timestamp: datetime | None = None,
) -> Path:
    """Persist the review report Markdown under `<root>/sessions/<timestamp>_<mode>.md`."""
    paths.ensure_dirs()
    target = paths.session_report_path(
        timestamp=timestamp or report.created_at,
        mode=report.mode,
        suffix=".md",
    )
    # Avoid overwriting if two reports happen within the same second.
    counter = 1
    candidate = target
    while candidate.exists():
        candidate = target.with_name(f"{target.stem}_{counter}{target.suffix}")
        counter += 1
    candidate.write_text(report.markdown, encoding="utf-8")
    report.saved_path = candidate
    return candidate


def list_saved_sessions(paths: StoragePaths) -> list[Path]:
    """Return saved Markdown review files ordered newest-first."""
    if not paths.sessions_dir.exists():
        return []
    return sorted(
        (p for p in paths.sessions_dir.glob("*.md") if p.is_file()),
        key=lambda p: p.name,
        reverse=True,
    )
