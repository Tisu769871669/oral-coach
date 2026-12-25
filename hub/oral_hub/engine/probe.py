"""Engine URL validation and the authenticated health probe (no redirects, 5 s, ≤ 16 KB)."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from oral_hub.config import GRADIO_LABEL_RE

MAX_PROBE_BYTES = 16 * 1024
HOST_RE = re.compile(GRADIO_LABEL_RE + r"\.gradio\.live")  # used with fullmatch


def normalize_engine_url(url: Any, pattern: re.Pattern[str], *, strict: bool = True) -> str | None:
    """Canonical ``https://<id>.gradio.live`` (no trailing slash) or ``None`` if not acceptable."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if len(url) > 200 or not pattern.fullmatch(url):
        return None
    p = urlparse(url)
    if strict:
        if (p.scheme != "https" or p.port is not None or p.username or p.password or p.path not in ("", "/")
                or p.query or p.fragment or not HOST_RE.fullmatch(p.hostname or "")):
            return None
    elif p.username or p.password or p.query or p.fragment or p.path not in ("", "/"):
        return None
    return url.rstrip("/")


class EngineHttp:
    """httpx client for hub → engine calls (probe, shutdown). Redirects are never followed."""

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport

    def _client(self, timeout: float) -> httpx.Client:
        return httpx.Client(transport=self._transport, follow_redirects=False, timeout=timeout,
                            headers={"User-Agent": "oral-hub/1"})

    def probe(self, engine_url: str, client_token: str, engine_id: str) -> tuple[bool, str, dict[str, Any]]:
        try:
            with self._client(5.0) as c, c.stream(
                "GET", engine_url + "/avatar/api/health", headers={"Authorization": f"Bearer {client_token}"}
            ) as r:
                if r.status_code != 200:
                    return False, f"HTTP {r.status_code}", {}
                body = b""
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > MAX_PROBE_BYTES:
                        return False, "response too large", {}
        except httpx.HTTPError as exc:
            return False, type(exc).__name__, {}
        try:
            data = json.loads(body.decode("utf-8"))
        except ValueError:
            return False, "bad json", {}
        if not isinstance(data, dict) or data.get("engine_id") != engine_id:
            return False, "engine_id mismatch", {}
        return True, "ok", data

    def shutdown(self, engine_url: str, client_token: str) -> bool:
        try:
            with self._client(10.0) as c:
                r = c.post(engine_url + "/avatar/api/engine/shutdown", json={},
                           headers={"Authorization": f"Bearer {client_token}"})
            return r.status_code in (200, 202)
        except httpx.HTTPError:
            return False
