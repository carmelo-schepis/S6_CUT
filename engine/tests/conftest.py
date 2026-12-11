from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

_test_root = Path(tempfile.mkdtemp(prefix="s6-cut-tests-"))
atexit.register(shutil.rmtree, _test_root, ignore_errors=True)
# Assigned, not defaulted: the engine container's Compose environment already sets
# these (/app/data and a 4-slot queue), and tests must never use a real data folder.
os.environ["S6_DATA_PATH"] = str(_test_root / "app-data")
os.environ["S6_MAX_QUEUED_JOBS"] = "12"

_LIVE_JOB_STATES = ("queued", "active", "recovered", "paused", "stalled")


@pytest.fixture()
def tmp_path():
    """Environment-safe per-test path removed after test-owned handles close."""
    path = Path(tempfile.mkdtemp(prefix="case-", dir=_test_root))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(autouse=True)
def reset_creation_rate_limit():
    """Project creation is limited to 10 per minute per client; tests share one
    TestClient address, so a long suite would otherwise trip a 429 depending on
    how fast the preceding tests ran."""
    module = sys.modules.get("engine.app")
    if module is not None:
        module.creation_times.clear()
    yield


def reset_shared_engine() -> None:
    """Give the app's global engine a clean queue and no live jobs.

    Every ``TestClient(app)`` runs the lifespan on a new event loop, but the
    global managers' asyncio queues bind to the first loop that waits on them.
    A later session's worker then dies on an empty ``queue.get()``, nothing is
    drained, and each engine start re-feeds every leftover queued/recovered job
    from the shared test DB, so a later test hits "queue is full" (HTTP 429).
    """
    module = sys.modules.get("engine.app")
    if module is None:
        return
    # Only ever touch the throwaway session data folder.
    if not Path(module.settings.data_path).resolve().is_relative_to(_test_root.resolve()):
        return
    manager, downloads = module.manager, module.video_downloads
    if manager.workers or downloads.workers:
        return  # An engine is still running; never swap a queue that is in use.
    with manager._queue_lock:
        manager.queue = asyncio.Queue(maxsize=manager.queue.maxsize)
        manager._queued_ids.clear()
        manager._pending_order.clear()
    downloads.queue = asyncio.Queue(maxsize=downloads.queue.maxsize)
    for job in module.db.list_jobs(states=_LIVE_JOB_STATES):
        if job.mode == "script":
            continue
        job.state, job.stage, job.stage_label = "failed", "failed", "Stopped by test teardown"
        module.db.save_job(job)


@pytest.fixture(autouse=True)
def isolate_shared_engine():
    """No test inherits queued work or a loop-bound queue from an earlier test."""
    reset_shared_engine()
    yield
    reset_shared_engine()
