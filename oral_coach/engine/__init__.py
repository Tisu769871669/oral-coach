"""v4 Colab engine: headless entry, access control, hub reporting and lifecycle.

* ``python -m oral_coach.engine`` -- headless start (oral-hub via ExperimentRunner).
* :mod:`oral_coach.engine.bootstrap` -- notebook cells 1-4 as functions (shared).
* :mod:`oral_coach.engine.config` / :mod:`~oral_coach.engine.auth` -- env config, tokens,
  the ASGI guard (auth + CORS) for every route.
* :mod:`oral_coach.engine.hub_client` -- register / phase / heartbeat / ingest + outbox.
* :mod:`oral_coach.engine.lifecycle` -- idle 15 min, hard 2 h, shutdown.
* :mod:`oral_coach.engine.serve` -- runtime glue + finalize.

Protocol: docs/protocol.md.
"""
