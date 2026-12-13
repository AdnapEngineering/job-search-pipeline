"""File locks for every way the pipeline is started (cron wrapper, `uv run job-search`, side scripts).

- run_lock(): held for a whole pipeline run, so two runs never overlap. Non-blocking: a second run raises
  AlreadyRunning and should exit quietly.
- state_lock(): held briefly around each read-modify-write of a shared state file (the blocklists, the applied
  companies, config.json's summary_block_id), so two writers cannot drop each other's additions.

They are separate files because flock locks belong to an open file: one process locking the same file twice,
through two opens, would block on itself. state_lock() is reentrant within a thread for the same reason.
On a system without fcntl (native Windows) only the in-process part of the locking applies.
"""
import contextlib
import os
import threading
from collections.abc import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - native Windows
    fcntl = None  # type: ignore[assignment]

from job_search_pipeline.core.config import get_path

LOCK_DIR = os.path.dirname(get_path("blocklist"))
RUN_LOCK_PATH = os.path.join(LOCK_DIR, ".pipeline_run.lock")
STATE_LOCK_PATH = os.path.join(LOCK_DIR, ".state.lock")

_state_thread_lock = threading.Lock()
_held = threading.local()


class AlreadyRunning(RuntimeError):
    """Another process holds the run lock."""


@contextlib.contextmanager
def _flock(path: str, blocking: bool) -> Iterator[None]:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        if fcntl is not None:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                raise AlreadyRunning(path) from None
        yield  # closing the file releases the lock, also when the process dies


@contextlib.contextmanager
def run_lock() -> Iterator[None]:
    """Hold the pipeline run lock, or raise AlreadyRunning when another run holds it."""
    with _flock(RUN_LOCK_PATH, blocking=False):
        yield


@contextlib.contextmanager
def state_lock() -> Iterator[None]:
    """Hold the shared-state lock, waiting for it; nested use in the same thread is a no-op."""
    if getattr(_held, "state", False):
        yield
        return
    with _state_thread_lock, _flock(STATE_LOCK_PATH, blocking=True):
        _held.state = True
        try:
            yield
        finally:
            _held.state = False
