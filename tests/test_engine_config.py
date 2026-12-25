"""Engine env configuration, env file, tokens (fake secrets only)."""

from __future__ import annotations

from pathlib import Path

import pytest

from oral_coach.engine.auth import BearerAuth, HmacAuth, derive_key, verify_hmac_headers
from oral_coach.engine.config import (
    HARD_LIMIT_S,
    IDLE_TIMEOUT_S,
    EngineConfig,
    EngineConfigError,
    default_env_file,
    load_env_file,
    parse_env_file,
    scrub,
)

FAKE_SESSION = "test-session-token-" + "x" * 24  # not real secrets
FAKE_CLIENT = "test-client-token-" + "c" * 24
FAKE_SHARED = "test-shared-secret-" + "y" * 24


def auto_env(**extra: str) -> dict[str, str]:
    env = {"ORAL_SESSION_TOKEN": FAKE_SESSION, "ORAL_CLIENT_TOKEN": FAKE_CLIENT, "ORAL_ENGINE_ID": "e-123",
           "ORAL_STARTED_AT": "1000"}
    env.update(extra)
    return env


def test_auto_mode_defaults() -> None:
    cfg = EngineConfig.from_env(auto_env(), secret_reader=None, now=1000.0)
    assert cfg.auth_mode == "auto" and cfg.auth_required and cfg.share
    assert cfg.hub_url == "https://oral.example.com"
    assert cfg.allowed_origins == ("https://oral.example.com",)
    assert cfg.expires_at == 1000 + 3 * 3600
    assert cfg.deadline == 1000 + 2 * 3600
    assert cfg.idle_timeout_s == 900 and cfg.idle_warning_s == 780
    assert cfg.hard_warning_s == 7200 - 120
    assert cfg.heartbeat_interval_s == 20


def test_auto_mode_uses_the_two_injected_tokens_and_hides_them() -> None:
    cfg = EngineConfig.from_env(auto_env(), secret_reader=None, now=1000.0)
    assert cfg.client_tokens() == [FAKE_CLIENT] and cfg.engine_token() == FAKE_CLIENT
    auth = cfg.hub_auth()
    assert isinstance(auth, BearerAuth) and auth.headers("POST", "/x", b"") == {"Authorization": f"Bearer {FAKE_SESSION}"}
    for text in (repr(cfg), str(cfg.public_summary()), repr(auth)):
        assert FAKE_SESSION not in text and FAKE_CLIENT not in text
    assert cfg.public_summary()["secret"] == "configured"
    with pytest.raises(EngineConfigError, match="同时"):
        EngineConfig.from_env({"ORAL_SESSION_TOKEN": FAKE_SESSION, "ORAL_ENGINE_ID": "e"}, secret_reader=None)
    with pytest.raises(EngineConfigError, match="不同"):
        EngineConfig.from_env(auto_env(ORAL_CLIENT_TOKEN=FAKE_SESSION), secret_reader=None)


def test_manual_mode_from_colab_secret_hmac_callbacks_and_derived_client_token() -> None:
    cfg = EngineConfig.from_env({}, secret_reader=lambda n: FAKE_SHARED if n == "ORAL_SHARED_SECRET" else None, now=5.0)
    assert cfg.auth_mode == "manual" and cfg.expires_at == 5.0 + 3 * 3600 and cfg.hub_url == "https://oral.example.com"
    from oral_coach.ulid import is_ulid

    assert is_ulid(cfg.engine_id)
    # the hub can derive the browser token from the shared secret + public engine id
    assert cfg.client_tokens() == [derive_key(FAKE_SHARED, "client", cfg.engine_id)]
    assert derive_key(FAKE_SHARED, "client", "other-engine") != cfg.engine_token()
    auth = cfg.hub_auth()
    assert isinstance(auth, HmacAuth)
    body = b'{"engine_id": "x"}'
    headers = auth.headers("POST", "/api/engine/register", body)
    assert FAKE_SHARED not in str(headers) and "Authorization" not in headers
    seen: set[str] = set()
    assert verify_hmac_headers(FAKE_SHARED, headers, "POST", "/api/engine/register", body, seen_nonces=seen)
    assert not verify_hmac_headers(FAKE_SHARED, headers, "POST", "/api/engine/register", body, seen_nonces=seen)  # replay
    assert not verify_hmac_headers(FAKE_SHARED, headers, "POST", "/api/engine/register", body + b" ")
    assert not verify_hmac_headers("wrong-secret-" + "z" * 20, headers, "POST", "/api/engine/register", body)
    assert not verify_hmac_headers(FAKE_SHARED, headers, "POST", "/api/engine/register", body, now=10**10)  # stale


def test_missing_credentials_and_bad_values() -> None:
    with pytest.raises(EngineConfigError, match="ORAL_SHARED_SECRET"):
        EngineConfig.from_env({}, secret_reader=None)
    with pytest.raises(EngineConfigError, match="太短"):
        EngineConfig.from_env(auto_env(ORAL_CLIENT_TOKEN="short"), secret_reader=None)
    with pytest.raises(EngineConfigError, match="ORAL_ENGINE_ID"):
        EngineConfig.from_env({"ORAL_SESSION_TOKEN": FAKE_SESSION, "ORAL_CLIENT_TOKEN": FAKE_CLIENT}, secret_reader=None)
    with pytest.raises(EngineConfigError, match="https"):
        EngineConfig.from_env(auto_env(ORAL_HUB_URL="http://evil.example"), secret_reader=None)
    with pytest.raises(EngineConfigError, match="来源"):
        EngineConfig.from_env(auto_env(ORAL_ALLOWED_ORIGINS="http://evil.example"), secret_reader=None)
    with pytest.raises(EngineConfigError):
        EngineConfig.from_env(auto_env(ORAL_ENGINE_ID="bad id with spaces"), secret_reader=None)
    try:
        EngineConfig.from_env({"ORAL_SESSION_TOKEN": FAKE_SESSION, "ORAL_CLIENT_TOKEN": FAKE_CLIENT}, secret_reader=None)
    except EngineConfigError as exc:
        assert FAKE_SESSION not in str(exc) and FAKE_CLIENT not in str(exc)


def test_limits_can_only_be_shortened() -> None:
    cfg = EngineConfig.from_env(auto_env(ORAL_HARD_LIMIT_S="99999", ORAL_IDLE_TIMEOUT_S="99999"), secret_reader=None, now=1000)
    assert cfg.hard_limit_s == HARD_LIMIT_S and cfg.idle_timeout_s == IDLE_TIMEOUT_S
    short = EngineConfig.from_env(auto_env(ORAL_HARD_LIMIT_S="60", ORAL_IDLE_TIMEOUT_S="30"), secret_reader=None, now=1000)
    assert short.hard_limit_s == 60 and short.idle_timeout_s == 30
    assert short.idle_warning_s == 26.0 and short.hard_warning_s == 54.0
    future = EngineConfig.from_env(auto_env(ORAL_STARTED_AT="99999999"), secret_reader=None, now=1000)
    assert future.started_at == 1000  # clock skew: clamp to now


def test_dev_mode() -> None:
    with pytest.raises(EngineConfigError, match="share"):
        EngineConfig.from_env({"ORAL_ENGINE_DEV": "1"}, secret_reader=None)
    cfg = EngineConfig.from_env({"ORAL_ENGINE_DEV": "1", "ORAL_SHARE": "0"}, secret_reader=None)
    assert cfg.dev and not cfg.auth_required and cfg.hub_url is None and not cfg.has_secret and cfg.hub_auth() is None
    assert "http://localhost" in cfg.allowed_origins and cfg.client_tokens() == []
    strict = EngineConfig.from_env({"ORAL_ENGINE_DEV": "1", "ORAL_SHARE": "0", "ORAL_DEV_REQUIRE_AUTH": "1"}, secret_reader=None)
    assert strict.auth_required
    manual_dev = EngineConfig.from_env({"ORAL_ENGINE_DEV": "1", "ORAL_SHARED_SECRET": FAKE_SHARED}, secret_reader=None)
    assert manual_dev.auth_mode == "manual" and manual_dev.auth_required


def test_env_file_parse_merge_and_delete(tmp_path: Path) -> None:
    text = ("# comment\nexport ORAL_ENGINE_ID=e-1\nORAL_SESSION_TOKEN='" + FAKE_SESSION + "'\nBROKEN LINE\n"
            "ORAL_HUB_URL=\"https://hub.example\"\n")
    assert parse_env_file(text) == {"ORAL_ENGINE_ID": "e-1", "ORAL_SESSION_TOKEN": FAKE_SESSION, "ORAL_HUB_URL": "https://hub.example"}
    f = tmp_path / "oral_engine.env"
    f.write_text(text, encoding="utf-8")
    env = {"ORAL_HUB_URL": "https://explicit.example"}
    loaded = load_env_file(f, env)
    assert sorted(loaded) == ["ORAL_ENGINE_ID", "ORAL_SESSION_TOKEN"]
    assert env["ORAL_HUB_URL"] == "https://explicit.example"  # explicit env wins
    assert not f.exists()  # token file removed after reading
    assert load_env_file(tmp_path / "missing.env", env) == []
    assert default_env_file({"AUTOLAB_WORK_DIR": "/content/work"}) == Path("/content/work/code/oral_engine.env")
    assert default_env_file({"ORAL_ENGINE_ENV_FILE": "/x.env", "AUTOLAB_WORK_DIR": "/w"}) == Path("/x.env")
    assert default_env_file({}) is None


def test_scrub() -> None:
    assert scrub(f"error near {FAKE_SESSION}!", [FAKE_SESSION]) == "error near ***!"


def test_env_file_never_carries_long_term_secrets(tmp_path: Path, capsys) -> None:
    f = tmp_path / "oral_engine.env"
    f.write_text(f"ORAL_SHARED_SECRET={FAKE_SHARED}\nHF_TOKEN=hf_fake_value_for_tests\nORAL_ENGINE_ID=e-1\n", encoding="utf-8")
    env: dict[str, str] = {}
    assert load_env_file(f, env) == ["ORAL_ENGINE_ID"]
    assert "ORAL_SHARED_SECRET" not in env and "HF_TOKEN" not in env
    out = capsys.readouterr().out
    assert "ORAL_SHARED_SECRET" in out and FAKE_SHARED not in out


def test_hub_off_and_assess_default() -> None:
    cfg = EngineConfig.from_env(auto_env(ORAL_HUB_URL="none"), secret_reader=None, now=1000.0)
    assert cfg.hub_url is None and cfg.assess_mode == "auto" and cfg.stage_timeout_s == 25 * 60
    assert EngineConfig.from_env(auto_env(ORAL_ASSESS="1"), secret_reader=None).assess_mode == "on"
