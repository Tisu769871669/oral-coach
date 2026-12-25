"""Drive-safe Hugging Face downloads.

On Google Drive's FUSE mount, ``huggingface_hub`` (seen with 0.36.2) races inside
``are_symlinks_supported()``: ``snapshot_download`` probes symlink support from its
worker threads at the same time, and one of them gets ``OSError: [Errno 5]
Input/output error`` from ``os.symlink`` (observed on Colab for
``moshika-pytorch-q8/README.md`` and faster-whisper's ``config.json``).

Mitigations applied to every download that lands on Drive:

1. probe ``are_symlinks_supported(cache_dir)`` once, single-threaded, before any
   download (the result is memoised per directory inside huggingface_hub);
2. ``max_workers=1`` for ``snapshot_download`` (no concurrent symlinking);
3. retry transient ``OSError`` (EIO and friends) a few times with backoff -- files that
   already finished are skipped by huggingface_hub on the retry.

Stdlib only at import time; huggingface_hub is imported lazily (or injected in tests).
"""

from __future__ import annotations

import errno
import time
from pathlib import Path
from typing import Any, Callable

TRANSIENT_ERRNOS = {errno.EIO, errno.EAGAIN, errno.EBUSY, errno.ESTALE, errno.ENOENT, errno.EEXIST}
DEFAULT_RETRIES = 3


def _hub() -> Any:
    import huggingface_hub  # type: ignore[import-not-found]

    return huggingface_hub


def prime_symlink_support(cache_dir: str | Path | None, *, hub: Any | None = None) -> bool | None:
    """Single-threaded ``are_symlinks_supported`` probe for ``cache_dir`` (None if unavailable)."""
    if cache_dir is None:
        return None
    hub = hub or _hub()
    Path(cache_dir).mkdir(parents=True, exist_ok=True)
    probe: Callable[..., bool] | None = None
    for holder in (getattr(hub, "file_download", None), hub):
        probe = getattr(holder, "are_symlinks_supported", None) if holder is not None else None
        if callable(probe):
            break
    if not callable(probe):
        return None
    for attempt in range(DEFAULT_RETRIES):
        try:
            return bool(probe(str(cache_dir)))
        except OSError:
            time.sleep(0.5 * (attempt + 1))
    return None


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in TRANSIENT_ERRNOS:
        return True
    # huggingface_hub sometimes wraps the OSError
    cause = exc.__cause__ or exc.__context__
    return isinstance(cause, OSError) and getattr(cause, "errno", None) in TRANSIENT_ERRNOS


def _with_retries(fn: Callable[[], Any], *, retries: int, sleep: Callable[[float], None]) -> Any:
    last: BaseException | None = None
    for attempt in range(max(1, retries)):
        try:
            return fn()
        except OSError as exc:  # includes huggingface_hub's IO errors
            if not _is_transient(exc) or attempt == retries - 1:
                raise
            last = exc
            sleep(1.0 * (attempt + 1))
    assert last is not None  # pragma: no cover
    raise last


def safe_snapshot_download(
    repo_id: str,
    *,
    cache_dir: str | Path | None = None,
    token: str | None = None,
    retries: int = DEFAULT_RETRIES,
    hub: Any | None = None,
    sleep: Callable[[float], None] = time.sleep,
    **kwargs: Any,
) -> str:
    """``snapshot_download`` with ``max_workers=1``, a symlink pre-probe and EIO retries."""
    hub = hub or _hub()
    prime_symlink_support(cache_dir, hub=hub)
    kwargs.setdefault("max_workers", 1)
    call_kwargs = dict(kwargs, repo_id=repo_id, token=token)
    if cache_dir is not None:
        call_kwargs["cache_dir"] = str(cache_dir)
    return _with_retries(lambda: hub.snapshot_download(**call_kwargs), retries=retries, sleep=sleep)


def safe_hf_hub_download(
    repo_id: str,
    filename: str,
    *,
    cache_dir: str | Path | None = None,
    token: str | None = None,
    retries: int = DEFAULT_RETRIES,
    hub: Any | None = None,
    sleep: Callable[[float], None] = time.sleep,
    **kwargs: Any,
) -> str:
    """``hf_hub_download`` with a symlink pre-probe and EIO retries."""
    hub = hub or _hub()
    prime_symlink_support(cache_dir, hub=hub)
    call_kwargs = dict(kwargs, repo_id=repo_id, filename=filename, token=token)
    if cache_dir is not None:
        call_kwargs["cache_dir"] = str(cache_dir)
    return _with_retries(lambda: hub.hf_hub_download(**call_kwargs), retries=retries, sleep=sleep)
