"""Notebook (manual backup) launch with the same guard / lifecycle / hub code as headless.

Cell 4 calls :func:`launch_notebook_engine`. Credentials come from Colab Secrets
(``ORAL_SHARED_SECRET``, same value as in oral-hub's EnvironmentFile): manual mode signs
hub callbacks with it (HMAC) and derives the browser token from it + the public
``engine_id``, so the hub can hand the token to the browser without another round trip.
Because the hub may not exist yet, the cell also shows a one-click login link with a
**one-time 2-minute** ticket for the engine-served pages (classic UI and legacy ``/avatar/``); it is
displayed in the notebook only, never printed to logs.

With ``auto_shutdown`` the idle (15 min) / hard (2 h) rules run here too; at the end the
review is generated and ingested (or written to ``oral-coach/outbox/`` on Drive) and the
Colab runtime is released with ``google.colab.runtime.unassign()``.
"""

from __future__ import annotations

import os
import threading
from typing import Any

from oral_coach.engine.auth import LOGIN_PATH, make_ticket
from oral_coach.engine.config import EngineConfig
from oral_coach.engine.hub_client import HubClient
from oral_coach.engine.lifecycle import Lifecycle
from oral_coach.engine.serve import EngineRuntime, default_outbox_dir, watch_warmup


def release_colab_runtime(code: int = 0) -> None:
    """Disconnect and delete the Colab runtime (stops CU usage); fall back to exiting."""
    try:
        from google.colab import runtime  # type: ignore[import-not-found]

        runtime.unassign()
    except Exception:
        os._exit(code)


class NotebookEngine:
    def __init__(self, runtime: EngineRuntime, launched: Any) -> None:
        self.runtime = runtime
        self.launched = launched

    def login_link(self) -> str:
        """Fresh one-time 2-minute login link for the classic UI / legacy page (notebook only)."""
        base = getattr(self.launched, "share_url", None) or getattr(self.launched, "local_url", "")
        cfg = self.runtime.cfg
        if not base or not cfg.has_secret:
            return base or ""
        return f"{base.rstrip('/')}{LOGIN_PATH}?ticket={make_ticket(cfg.engine_token(), scope="login")}&next=%2Favatar%2F"

    def shutdown(self) -> None:
        self.runtime.lifecycle.request_shutdown("user")


def launch_notebook_engine(
    coordinator: Any,
    *,
    hf_token: str | None = None,
    character: str = "maple",
    share: bool = True,
    auto_shutdown: bool = True,
    env: dict[str, str] | None = None,
) -> NotebookEngine:
    e = dict(os.environ if env is None else env)
    cfg = EngineConfig.from_env(e)
    hub = HubClient(cfg.hub_url, cfg.engine_id, cfg.hub_auth())
    runtime = EngineRuntime(cfg, hub=hub, lifecycle=Lifecycle(cfg), exit_fn=release_colab_runtime,
                            outbox_dir=default_outbox_dir(cfg, coordinator.paths.root_dir))
    runtime.coordinator = coordinator

    from oral_coach.engine.bootstrap import step4_launch

    launched = step4_launch(
        coordinator,
        character=character,
        share=share,
        hf_token=hf_token,
        guard=runtime.guard(),
        on_app_ready=runtime.on_app_ready,
        block=False,
    )
    runtime.launched = launched
    try:
        runtime.register(getattr(launched, "share_url", None), getattr(launched, "local_url", ""))
    except Exception as exc:  # noqa: BLE001 - hub not deployed yet: keep going
        print(f"ℹ️ 没能登记到 oral-hub（{type(exc).__name__}），页面仍可用下面的登录链接打开")

    watch_warmup(runtime, coordinator)
    if auto_shutdown:
        threading.Thread(target=runtime.serve_forever, name="oral-engine", daemon=True).start()
    engine = NotebookEngine(runtime, launched)
    try:
        from IPython.display import HTML, display  # type: ignore[import-not-found]

        link = engine.login_link()
        display(HTML(
            "<p style='font-size:15px'>🔐 引擎已开启访问控制。主入口：<b>https://oral.example.com</b>。"
            f"（引擎 ID：<code>{cfg.engine_id}</code>）。备用：<a href='{link}' target='_blank'>2 分钟内点这里登录本引擎页面（一次性）</a>"
            "（过期后运行 <code>engine.login_link()</code> 重新生成）。</p>"
        ))
    except Exception:
        pass
    return engine
