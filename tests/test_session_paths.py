"""Unit tests for Google Drive cache paths, env vars, and session report saving."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from oral_coach.paths import (
    configure_cache_env,
    read_hf_token,
    resolve_storage_paths,
)
from oral_coach.review import ReviewGenerator
from oral_coach.session import PracticeSession, list_saved_sessions, save_review_markdown


def test_resolve_storage_paths_prefers_mounted_drive(tmp_path: Path) -> None:
    fake_drive = tmp_path / "drive"
    (fake_drive / "MyDrive").mkdir(parents=True)

    paths = resolve_storage_paths(drive_mount=fake_drive, fallback_local=tmp_path / "local", create=True)
    assert paths.using_drive is True
    assert paths.root_dir == fake_drive / "MyDrive" / "oral-coach"
    assert paths.models_dir == paths.root_dir / "models"
    assert paths.sessions_dir == paths.root_dir / "sessions"
    assert paths.hf_cache_dir.exists()
    assert paths.whisper_dir.exists()
    assert paths.kokoro_dir.exists()
    assert paths.sessions_dir.exists()


def test_resolve_storage_paths_falls_back_to_local_when_drive_missing(tmp_path: Path) -> None:
    missing_drive = tmp_path / "no_drive"
    local_root = tmp_path / "local_data"

    paths = resolve_storage_paths(drive_mount=missing_drive, fallback_local=local_root, create=True)
    assert paths.using_drive is False
    assert paths.root_dir == local_root
    assert paths.sessions_dir == local_root / "sessions"


def test_configure_cache_env_sets_all_model_cache_vars(tmp_path: Path) -> None:
    paths = resolve_storage_paths(root_override=tmp_path / "oral-coach")
    env: dict[str, str] = {}
    updates = configure_cache_env(paths, env=env)

    assert env["HF_HOME"] == str(paths.hf_cache_dir)
    assert env["HF_HUB_CACHE"] == str(paths.hf_cache_dir / "hub")
    assert env["HUGGINGFACE_HUB_CACHE"] == str(paths.hf_cache_dir / "hub")
    assert env["TORCH_HOME"] == str(paths.models_dir / "torch")
    assert set(updates.keys()) == {
        "HF_HOME",
        "HF_HUB_CACHE",
        "HUGGINGFACE_HUB_CACHE",
        "TORCH_HOME",
        "XDG_CACHE_HOME",
    }


def test_save_review_markdown_avoids_collision_and_lists_newest_first(tmp_path: Path) -> None:
    paths = resolve_storage_paths(root_override=tmp_path / "oral-coach", create=True)
    gen = ReviewGenerator(generate_text=None)

    ts1 = datetime(2026, 12, 10, 9, 30, 0)
    ts2 = datetime(2026, 12, 10, 10, 45, 15)

    s1 = PracticeSession(mode="coach")
    s1.add_turn("user", "Hello there, how are you doing today?")
    r1 = gen.generate(s1, paths=paths, created_at=ts1, save=True)
    # Save another report with exact same timestamp to verify non-destructive suffixing.
    r1_dup_path = save_review_markdown(r1, paths, timestamp=ts1)

    s2 = PracticeSession(mode="duplex")
    s2.add_turn("user", "Let's practice quick replies!")
    r2 = gen.generate(s2, paths=paths, created_at=ts2, save=True)

    assert r1_dup_path.name == "2026-12-10_09-30-00_coach_1.md"
    assert r2.saved_path is not None
    assert r2.saved_path.name == "2026-12-10_10-45-15_duplex.md"

    listed = list_saved_sessions(paths)
    assert [p.name for p in listed] == [
        "2026-12-10_10-45-15_duplex.md",
        "2026-12-10_09-30-00_coach_1.md",
        "2026-12-10_09-30-00_coach.md",
    ]


def test_read_hf_token_from_env() -> None:
    assert read_hf_token(env={}) is None
    assert read_hf_token(env={"HF_TOKEN": "   "}) is None
    assert read_hf_token(env={"HF_TOKEN": "  tok_abc  "}) == "tok_abc"
    assert read_hf_token(env={"HUGGING_FACE_HUB_TOKEN": "tok_xyz"}) == "tok_xyz"
