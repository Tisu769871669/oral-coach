"""Engine share-URL validation: one DNS label (``-`` allowed inside), fullmatch, same regex as the engine.

The engine side (``oral_coach/engine/hub_client.py`` and ``tools/engine_smoke.py``) only reports
URLs matching its ``GRADIO_LIVE_RE``; the hub must accept exactly the same set, or a real engine
would be refused at ``register`` (or the hub would accept hosts the engine never produces).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from oral_hub.config import GRADIO_LIVE_RE, Settings
from oral_hub.engine.probe import HOST_RE, normalize_engine_url
from tests.conftest import REPO

GOOD = [
    "https://abc123.gradio.live",
    "https://abc123.gradio.live/",
    "https://0123abcd4567ef89.gradio.live",
    "https://a.gradio.live",
    "https://9.gradio.live",
    "https://abc-123.gradio.live",
    "https://a-b-c-d.gradio.live/",
    "https://a--b.gradio.live",
    "https://" + "a" * 63 + ".gradio.live",
    "https://a" + "-" * 61 + "b.gradio.live",
]
BAD = [
    "http://abc.gradio.live",                  # not https
    "https://-abc.gradio.live",                # leading hyphen
    "https://abc-.gradio.live",                # trailing hyphen
    "https://-.gradio.live",
    "https://ABC.gradio.live",                 # upper case
    "https://ab_c.gradio.live",                # underscore
    "https://a.b.gradio.live",                 # nested subdomain
    "https://x-y.z.gradio.live",
    "https://.gradio.live",                    # empty label
    "https://gradio.live",
    "https://" + "a" * 64 + ".gradio.live",    # label > 63
    "https://abc.gradio.live:8443",            # port
    "https://user@abc.gradio.live",            # userinfo
    "https://abc.gradio.live/x",               # path
    "https://abc.gradio.live//",
    "https://abc.gradio.live?x=1",             # query
    "https://abc.gradio.live#f",               # fragment
    "https://abc.gradio.live.evil.com",        # suffix attack
    "https://abc.gradio.livex",
    "https://abcxgradio.live",                 # unescaped dot
    "https://169.254.169.254",
    "",
]


def _engine_regex(path: Path) -> str:
    """The pattern string of the module-level ``GRADIO_LIVE_RE = re.compile(r"...")`` in ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "GRADIO_LIVE_RE" for t in node.targets):
            call = node.value
            assert isinstance(call, ast.Call) and isinstance(call.args[0], ast.Constant)
            return call.args[0].value
    raise AssertionError(f"GRADIO_LIVE_RE not found in {path}")


@pytest.mark.parametrize("url", GOOD)
def test_good_urls_accepted(url: str) -> None:
    assert re.fullmatch(GRADIO_LIVE_RE, url)
    assert normalize_engine_url(url, re.compile(GRADIO_LIVE_RE)) == url.rstrip("/")


@pytest.mark.parametrize("url", BAD)
def test_bad_urls_rejected(url: str) -> None:
    assert normalize_engine_url(url, re.compile(GRADIO_LIVE_RE)) is None


def test_bad_urls_never_fullmatch_the_regex() -> None:
    # Path/query/port rejections must not depend on urlparse alone: the regex itself refuses them.
    # (normalize_engine_url strips surrounding whitespace first, like the engine's is_gradio_live_url;
    # a bare `$` with .match would still accept a trailing newline, fullmatch does not.)
    for url in BAD + ["https://abc.gradio.live\n"]:
        assert not re.fullmatch(GRADIO_LIVE_RE, url), url


def test_host_re_is_one_label() -> None:
    assert HOST_RE.fullmatch("abc-123.gradio.live")
    for host in ("a.b.gradio.live", "-a.gradio.live", "a-.gradio.live", "abc.gradio.live.evil.com", "gradio.live"):
        assert not HOST_RE.fullmatch(host), host


def test_production_settings_use_the_pinned_regex(tmp_path: Path) -> None:
    s = Settings(data_dir=tmp_path, dev=False, engine_url_re=r".*")
    assert s.engine_url_pattern.pattern == GRADIO_LIVE_RE  # the dev override is ignored outside dev


def test_hub_and_engine_regex_identical() -> None:
    """hub config == engine hub_client == tools/engine_smoke (same source string, not just same language)."""
    engine = _engine_regex(REPO / "oral_coach" / "engine" / "hub_client.py")
    smoke = _engine_regex(REPO / "tools" / "engine_smoke.py")
    assert GRADIO_LIVE_RE == engine == smoke
    # the hub's host check is the same label
    label = engine.removeprefix("^https://").removesuffix(r"\.gradio\.live/?$")
    assert HOST_RE.pattern == label + r"\.gradio\.live"


def test_webapp_manual_url_pattern_matches() -> None:
    """The manual-connect <input pattern> in the PWA accepts the same label (``\\-`` because of the v flag)."""
    src = (REPO / "webapp" / "js" / "ui.js").read_text(encoding="utf-8")
    m = re.search(r'id="manual-url"[^>]*pattern="([^"]+)"', src)
    assert m, "manual-url input not found"
    js = m.group(1).replace("\\\\", "\\").replace(r"\-", "-")  # JS template string → regex source
    assert "^" + js + "$" == GRADIO_LIVE_RE
