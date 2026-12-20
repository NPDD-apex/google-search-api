"""Worker pool management: runtime scaling and per-worker browser restart."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ai_mode_mcp.worker_pool import WorkerBusyError, WorkerPool  # noqa: E402


class FakeEngine:
    def __init__(self, index: int):
        self.factory_index = index
        self.worker_index = -1
        self.browser_ready = True
        self.closed = 0
        self.resets = 0

    def close_browser(self):
        self.closed += 1
        self.browser_ready = False

    def reset_browser(self):
        self.resets += 1
        self.close_browser()
        return self.browser_ready

    def warm_browser(self):
        self.browser_ready = True
        return True


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_scale_up_creates_workers_and_scale_down_closes_removed_engines():
    created: list[FakeEngine] = []

    def factory(index: int) -> FakeEngine:
        engine = FakeEngine(index)
        created.append(engine)
        return engine

    pool = WorkerPool(1, factory, max_size=3)
    try:
        result = pool.resize(3)
        assert result == {"size": 3, "previous": 1, "added": [1, 2], "removed": []}
        assert pool.size == 3
        assert pool.run_on(1, lambda eng: eng.worker_index) == 1
        assert pool.run_on(2, lambda eng: eng.worker_index) == 2
        snap = pool.snapshot()
        assert snap["size"] == 3
        assert snap["max_size"] == 3
        assert [w["index"] for w in snap["workers"]] == [0, 1, 2]
        assert [w["browser_ready"] for w in snap["workers"]] == [False, True, True]

        result = pool.resize(1)
        assert result["removed"] == [1, 2]
        assert result["added"] == []
        assert pool.size == 1
        assert created[0].closed == 1
        assert created[1].closed == 1
        assert [w["index"] for w in pool.snapshot()["workers"]] == [0]
    finally:
        pool.shutdown()


def test_scale_down_rejects_busy_worker_then_succeeds_when_idle():
    pool = WorkerPool(2, lambda index: FakeEngine(index), max_size=3)
    entered = threading.Event()
    release = threading.Event()

    def blocking_job(eng):
        entered.set()
        release.wait(3)
        return "done"

    thread = threading.Thread(target=lambda: pool.run_on(1, blocking_job))
    thread.start()
    try:
        assert entered.wait(2.0)
        with pytest.raises(WorkerBusyError) as exc:
            pool.resize(1)
        assert exc.value.busy == [1]
        assert pool.size == 2
        assert [w["index"] for w in pool.snapshot()["workers"]] == [0, 1]
    finally:
        release.set()
        thread.join(2.0)
        pool.shutdown()


def test_resize_validates_bounds():
    pool = WorkerPool(2, lambda index: FakeEngine(index), max_size=3)
    try:
        with pytest.raises(ValueError):
            pool.resize(0)
        with pytest.raises(ValueError):
            pool.resize(4)
        assert pool.size == 2
    finally:
        pool.shutdown()


def test_reset_worker_runs_on_its_own_thread_and_reports_ready_state():
    created: dict[int, FakeEngine] = {}

    def factory(index: int) -> FakeEngine:
        engine = FakeEngine(index)
        created[index] = engine
        return engine

    pool = WorkerPool(2, factory)
    try:
        assert pool.run_on(1, lambda eng: eng.worker_index) == 1
        assert pool.snapshot()["workers"][1]["browser_ready"] is True
        assert pool.reset_worker(1) is False
        assert created[1].resets == 1
        assert created[1].closed == 1
        assert pool.snapshot()["workers"][1]["browser_ready"] is False

        pool.run_on(1, lambda eng: eng.warm_browser())
        assert pool.snapshot()["workers"][1]["browser_ready"] is True
        with pytest.raises(IndexError):
            pool.reset_worker(5)
    finally:
        pool.shutdown()


def test_reset_worker_rejects_busy_worker():
    pool = WorkerPool(1, lambda index: FakeEngine(index))
    entered = threading.Event()
    release = threading.Event()

    def blocking_job(eng):
        entered.set()
        release.wait(3)

    thread = threading.Thread(target=lambda: pool.run_on(0, blocking_job))
    thread.start()
    try:
        assert entered.wait(2.0)
        with pytest.raises(WorkerBusyError) as exc:
            pool.reset_worker(0)
        assert exc.value.busy == [0]
    finally:
        release.set()
        thread.join(2.0)
        assert _wait_until(lambda: not pool.snapshot()["workers"][0]["busy"])
        pool.shutdown()
