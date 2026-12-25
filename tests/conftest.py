"""Shared test guards."""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _no_real_drive_and_fresh_assess_decision(monkeypatch, tmp_path_factory):
    """Never reach a real rclone remote; never leak the ORAL_ASSESS=auto decision between tests."""
    from oral_coach.assess.gate import DECISION_ENV

    monkeypatch.setenv("ORAL_RCLONE_CONF", str(tmp_path_factory.getbasetemp() / "no-such-rclone.conf"))
    os.environ.pop(DECISION_ENV, None)
    yield
    os.environ.pop(DECISION_ENV, None)
