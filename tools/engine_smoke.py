#!/usr/bin/env python3
"""Black-box checks of a running engine through its real ``https://<id>.gradio.live`` URL.

Run from any machine with internet (oral-hub server, a laptop) while the engine is up
stdlib only. Prints a JSON report; exit code 1 if a check failed.
The client token is read from ``ORAL_CLIENT_TOKEN`` (env, never a CLI argument, so it does
not land in shell history) and is never printed.

    ORAL_CLIENT_TOKEN=... python tools/engine_smoke.py https://0123abcd.gradio.live [--talk] [--finish] [--assess]

``--assess`` (docs/scoring.md): synthesise a sentence with ``/tts``, score it with
``/assess`` once while idle and once while a text turn is streaming from the LLM, and record
the round trip, ``timing_ms``, ``validated`` and which calibration / head produced the scores.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any

HUB = "https://oral.example.com"
EVIL = "https://evil.example"
GRADIO_LIVE_RE = re.compile(r"^https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.gradio\.live/?$")  # = hub_client
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # noqa: ANN002
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def call(method: str, url: str, *, headers: dict[str, str] | None = None, body: Any = None,
         timeout: float = 30.0) -> tuple[int, dict[str, str], bytes]:
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("engine_url")
    ap.add_argument("--talk", action="store_true", help="session/start + one text turn (needs the LLM ready)")
    ap.add_argument("--finish", action="store_true", help="also session/finish and wait for the review")
    ap.add_argument("--assess", action="store_true", help="/tts -> /assess, idle and during an LLM turn")
    args = ap.parse_args(argv)
    base = args.engine_url.rstrip("/")
    token = os.environ.get("ORAL_CLIENT_TOKEN", "")
    if not token:
        print("set ORAL_CLIENT_TOKEN", file=sys.stderr)
        return 2
    auth = {"Authorization": f"Bearer {token}"}
    results: list[dict[str, Any]] = []

    def check(name: str, ok: bool, **info: Any) -> bool:
        results.append({"check": name, "ok": bool(ok), **info})
        return ok

    check("register regex", bool(GRADIO_LIVE_RE.fullmatch(base)), url=base)
    st, _h, _b = call("GET", base + "/engine/health")
    check("health (no auth)", st == 200, status=st)
    st, h, _b = call("OPTIONS", base + "/avatar/api/health", headers={
        "Origin": HUB, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"})
    check("preflight from hub", st == 204 and h.get("access-control-allow-origin") == HUB
          and "access-control-allow-credentials" not in h, status=st, acao=h.get("access-control-allow-origin"))
    st, h, _b = call("OPTIONS", base + "/avatar/api/health", headers={"Origin": EVIL, "Access-Control-Request-Method": "GET"})
    check("preflight from other origin refused", st == 403 and "access-control-allow-origin" not in h, status=st)
    st, h, _b = call("OPTIONS", base + "/avatar/coach/webrtc/offer", headers={
        "Origin": HUB, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization, content-type"})
    check("webrtc offer preflight", st == 204 and h.get("access-control-allow-origin") == HUB, status=st)
    st, _h, _b = call("GET", base + "/avatar/api/health")
    check("no token -> 401", st == 401, status=st)
    st, h, b = call("GET", base + "/avatar/api/health", headers={**auth, "Origin": HUB})
    health = json.loads(b or b"{}") if st == 200 else {}
    check("health with token from hub origin", st == 200 and h.get("access-control-allow-origin") == HUB
          and "access-control-allow-credentials" not in h, status=st, engine_id=health.get("engine_id"),
          ready=health.get("ready"))
    st, _h, _b = call("GET", base + "/avatar/api/health", headers={**auth, "Origin": EVIL})
    check("token + other origin -> 403", st == 403, status=st)
    st, _h, _b = call("GET", base + "/", headers={**auth, "Origin": "null"})
    check("Origin null -> 403", st == 403, status=st)

    # SSE via fetch-style streaming with the Bearer header
    t0 = time.monotonic()
    req = urllib.request.Request(base + "/avatar/api/events", headers={**auth, "Origin": HUB, "Accept": "text/event-stream"})
    first = ""
    try:
        with OPENER.open(req, timeout=25) as r:
            ctype = r.headers.get("content-type", "")
            buf = b""
            while time.monotonic() - t0 < 25 and b"\n\n" not in buf:
                chunk = r.read1(1024) if hasattr(r, "read1") else r.read(64)
                if not chunk:
                    break
                buf += chunk
            first = buf.decode("utf-8", "replace")[:80]
        check("SSE streams through the proxy", "text/event-stream" in ctype and bool(first),
              first_frame=first.splitlines()[0] if first else "", seconds=round(time.monotonic() - t0, 2))
    except Exception as exc:  # noqa: BLE001
        check("SSE streams through the proxy", False, error=type(exc).__name__)
    st, _h, _b = call("GET", base + "/avatar/api/events?token=" + token)
    check("token in URL refused", st == 401, status=st)

    st, _h, b = call("POST", base + "/avatar/api/engine/login-ticket", headers=auth, body={})
    ticket = json.loads(b or b"{}").get("ticket", "") if st == 200 else ""
    st1, h1, _b = call("GET", base + f"/engine/login?ticket={ticket}&next=%2F")
    st2, _h2, _b = call("GET", base + f"/engine/login?ticket={ticket}&next=%2F")
    check("login ticket is one-time", st1 == 303 and "oc_engine=" in h1.get("set-cookie", "") and st2 == 401,
          first=st1, second=st2)
    st, _h, b = call("GET", base + "/avatar/api/engine/status", headers=auth)
    status = json.loads(b or b"{}") if st == 200 else {}
    check("status", st == 200 and status.get("extendable") is False, seen_hosts=status.get("seen_hosts"),
          stage=status.get("stage"), hard_remaining_s=status.get("hard_remaining_s"),
          gpu_mem_used_mb=status.get("gpu_mem_used_mb"), assessment=status.get("assessment"),
          assess_decision=status.get("assess_decision"))

    if args.talk or args.finish:
        st, _h, b = call("POST", base + "/avatar/api/session/start", headers=auth, body={"mode": "coach", "level": "B1"})
        sid = json.loads(b or b"{}").get("session_id", "") if st == 200 else ""
        check("session/start returns a ULID", st == 200 and bool(ULID_RE.match(sid)), status=st)
        st, _h, b = call("POST", base + "/avatar/api/coach/text", headers=auth,
                         body={"text": "Yesterday I go to the park with my friends and we play football."}, timeout=120)
        check("text turn", st == 200 and bool(json.loads(b or b"{}").get("reply")), status=st)
        if args.finish and sid:
            st, _h, _b = call("POST", base + "/avatar/api/session/finish", headers=auth, body={"session_id": sid})
            ok = False
            review: dict[str, Any] = {}
            for _ in range(60):
                time.sleep(5)
                s2, _h, b = call("GET", base + f"/avatar/api/session/{sid}/review", headers=auth)
                data = json.loads(b or b"{}") if s2 == 200 else {}
                if data.get("status") in ("ready", "failed"):
                    ok, review = data.get("status") == "ready", data
                    break
            check("session/finish -> review", ok, hub_saved=review.get("hub_saved"),
                  sentences=len((review.get("review") or {}).get("sentences") or []))

    if args.assess:
        assess_checks(base, auth, check)

    failed = [r for r in results if not r["ok"]]
    print(json.dumps({"engine": base, "passed": len(results) - len(failed), "failed": len(failed), "results": results},
                     indent=2, ensure_ascii=False))
    return 1 if failed else 0


ASSESS_TEXT = "I would like a cup of coffee, please."


def assess_once(base: str, auth: dict[str, str], audio: str) -> dict[str, Any]:
    t0 = time.monotonic()
    st, _h, b = call("POST", base + "/avatar/api/assess", headers=auth,
                     body={"audio": audio, "reference_text": ASSESS_TEXT}, timeout=120)
    data = json.loads(b or b"{}") if st == 200 else {}
    full = data.get("assessment") or {}
    return {"status": st, "round_trip_ms": round(1000 * (time.monotonic() - t0)), "overall": data.get("overall"),
            "validated": data.get("validated"), "validated_fluency": data.get("validated_fluency"),
            "calibration": full.get("calibration"), "timing_ms": full.get("timing_ms"),
            "model": (full.get("model") or {}).get("pronunciation")}


def assess_checks(base: str, auth: dict[str, str], check: Any) -> None:
    st, _h, b = call("POST", base + "/avatar/api/tts", headers=auth, body={"text": ASSESS_TEXT, "speed": 0.9}, timeout=60)
    audio = json.loads(b or b"{}").get("audio", "") if st == 200 else ""
    if not check("tts for assess", bool(audio), status=st):
        return
    idle = assess_once(base, auth, audio)
    check("assess (idle)", idle["status"] == 200 and idle["overall"] is not None, **idle)
    turn: dict[str, Any] = {}

    def talk() -> None:
        t0 = time.monotonic()
        s, _h, _b = call("POST", base + "/avatar/api/coach/text", headers=auth,
                         body={"text": "Can you tell me a long story about your favourite city?"}, timeout=180)
        turn.update(status=s, seconds=round(time.monotonic() - t0, 1))

    th = threading.Thread(target=talk, daemon=True)
    th.start()
    time.sleep(1.5)  # let the LLM start streaming
    busy = assess_once(base, auth, audio)
    th.join(200)
    check("assess (during an LLM turn)", busy["status"] == 200 and busy["overall"] is not None,
          **busy, llm_turn=turn, slowdown_ms=busy["round_trip_ms"] - idle["round_trip_ms"])


if __name__ == "__main__":
    raise SystemExit(main())
