"""Thread-pinned worker pool for AIEngine instances.

Why: the anonymous real-Chrome path uses Playwright's sync API, which is bound
to the thread that created it (greenlet switch fails from other threads).
FastAPI runs sync endpoints in a thread pool, so each engine must live on a
dedicated, long-lived worker thread. Requests wait for a free worker, the job
runs on that worker's thread, and results/events come back over a queue.

A worker owns one AIEngine (and, in anonymous mode, one Chrome instance with
its own profile dir + debug port). ``size`` bounds parallel upstream requests.
"""
from __future__ import annotations

import inspect
import queue
import threading
import time
from typing import Any, Callable, Iterator

_END = "__ai_mode_worker_end__"
_ITEM = "item"
_OK = "ok"
_ERROR = "error"


class WorkerBusyError(RuntimeError):
    """Raised when a worker operation needs an idle worker but it is busy."""

    def __init__(self, message: str, busy: list[int] | None = None):
        super().__init__(message)
        self.busy = list(busy or [])


class WorkerPool:
    """Fixed-size pool of threads, each with a lazily created engine."""

    def __init__(
        self,
        size: int,
        factory: Callable[[int], Any],
        max_size: int = 10,
    ):
        self._max_size = max(1, int(max_size))
        self._size = max(1, min(int(size), self._max_size))
        self._factory = factory
        self._workers = [_Worker(i, factory) for i in range(self._size)]
        self._cond = threading.Condition()
        self._free: list[int] = list(range(self._size))
        self._waiting = 0
        self._closed = False

    @property
    def size(self) -> int:
        return self._size

    @property
    def max_size(self) -> int:
        return self._max_size

    def _acquire(self, timeout: float | None = 120.0) -> "_Worker":
        with self._cond:
            deadline = None if timeout is None else time.time() + timeout
            self._waiting += 1
            try:
                while not self._free:
                    if self._closed:
                        raise RuntimeError("worker pool is closed")
                    if deadline is not None:
                        remaining = deadline - time.time()
                        if remaining <= 0:
                            raise TimeoutError(
                                "all workers busy; try again in a moment"
                            )
                        self._cond.wait(remaining)
                    else:
                        self._cond.wait()
                # LIFO: reuse the most recently freed worker so its warm Chrome
                # (and reused chat thread) is picked again for serial traffic.
                idx = self._free.pop()
            finally:
                self._waiting -= 1
        return self._workers[idx]

    def _acquire_index(self, index: int, timeout: float | None = 120.0) -> "_Worker":
        if index < 0 or index >= self._size:
            raise ValueError(f"worker index out of range: {index}")
        with self._cond:
            deadline = None if timeout is None else time.time() + timeout
            self._waiting += 1
            try:
                while index not in self._free:
                    if self._closed:
                        raise RuntimeError("worker pool is closed")
                    if deadline is not None:
                        remaining = deadline - time.time()
                        if remaining <= 0:
                            raise TimeoutError(
                                "all workers busy; try again in a moment"
                            )
                        self._cond.wait(remaining)
                    else:
                        self._cond.wait()
                self._free.remove(index)
            finally:
                self._waiting -= 1
        return self._workers[index]

    def _release(self, worker: "_Worker") -> None:
        with self._cond:
            self._free.append(worker.index)
            self._cond.notify()

    def run(
        self,
        fn: Callable[[Any], Any],
        timeout: float | None = 120.0,
        label: str = "",
    ):
        """Run ``fn(engine)`` on a free worker and return its result."""
        worker = self._acquire(timeout)
        try:
            return worker.call(fn, label)
        finally:
            self._release(worker)

    def stream(
        self,
        fn: Callable[[Any], Iterator[Any]],
        timeout: float | None = 120.0,
        label: str = "",
    ):
        """Run generator ``fn(engine)`` on a free worker and yield its items."""
        worker = self._acquire(timeout)
        try:
            yield from worker.stream_call(fn, label)
        finally:
            self._release(worker)

    def run_on(
        self,
        index: int,
        fn: Callable[[Any], Any],
        timeout: float | None = 120.0,
        label: str = "",
    ):
        """Run ``fn(engine)`` on a specific worker (thread/Chrome session affinity)."""
        worker = self._acquire_index(index, timeout)
        try:
            return worker.call(fn, label)
        finally:
            self._release(worker)

    def stream_on(
        self,
        index: int,
        fn: Callable[[Any], Iterator[Any]],
        timeout: float | None = 120.0,
        label: str = "",
    ):
        """Stream generator ``fn(engine)`` on a specific worker."""
        worker = self._acquire_index(index, timeout)
        try:
            yield from worker.stream_call(fn, label)
        finally:
            self._release(worker)

    def snapshot(self) -> dict[str, Any]:
        with self._cond:
            free = list(self._free)
            waiting = self._waiting
        return {
            "size": self._size,
            "max_size": self._max_size,
            "free": free,
            "waiting": waiting,
            "workers": [w.snapshot() for w in self._workers],
        }

    def resize(self, size: int) -> dict[str, Any]:
        """Change pool size at runtime; only idle high-index workers can be removed."""
        if self._closed:
            raise RuntimeError("worker pool is closed")
        size = int(size)
        if size < 1 or size > self._max_size:
            raise ValueError(f"worker size must be between 1 and {self._max_size}")

        removed: list[_Worker] = []
        added: list[int] = []
        with self._cond:
            previous = self._size
            if size == previous:
                return {
                    "size": previous,
                    "previous": previous,
                    "added": [],
                    "removed": [],
                }
            if size < previous:
                busy = [i for i in range(size, previous) if i not in self._free]
                if busy:
                    raise WorkerBusyError(f"workers busy: {busy}", busy)
                for i in range(size, previous):
                    self._free.remove(i)
                removed = self._workers[size:]
                del self._workers[size:]
                self._size = size
            else:
                for i in range(previous, size):
                    self._workers.append(_Worker(i, self._factory))
                    self._free.append(i)
                    added.append(i)
                self._size = size
            self._cond.notify_all()

        for worker in removed:
            try:
                worker.shutdown()
            except Exception:
                pass
        return {
            "size": size,
            "previous": previous,
            "added": added,
            "removed": [worker.index for worker in removed],
        }

    def reset_worker(self, index: int) -> bool:
        """Close one idle worker's browser on its own thread, keeping its profile."""
        with self._cond:
            if index < 0 or index >= self._size:
                raise IndexError("worker index out of range")
        try:
            worker = self._acquire_index(index, timeout=0)
        except TimeoutError as exc:
            raise WorkerBusyError(f"worker {index} is busy", [index]) from exc
        try:
            return worker.reset_browser()
        finally:
            self._release(worker)

    def shutdown(self) -> None:
        """Stop all worker threads and close their browsers (used on teardown)."""
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._size = 0
            self._free.clear()
            workers = list(self._workers)
            self._workers = []
            self._cond.notify_all()
        for worker in workers:
            try:
                worker.shutdown()
            except Exception:
                pass


def _is_ready(engine: Any) -> bool:
    """Read browser readiness from engines that expose it as a method or attribute."""
    value = getattr(engine, "browser_ready", False)
    if callable(value):
        try:
            value = value()
        except Exception:
            value = False
    return bool(value)


class _Worker:
    def __init__(self, index: int, factory: Callable[[int], Any]):
        self.index = index
        self._factory = factory
        self._engine: Any = None
        self._jobs: "queue.Queue[tuple[Callable[[Any], Any], queue.Queue, str] | None]" = (
            queue.Queue()
        )
        self._busy = False
        self._task = ""
        self._task_started = 0.0
        self._done = 0
        self._errors = 0
        self._last_duration_ms = 0.0
        self._last_error = ""
        self._last_error_at = 0.0
        self._thread = threading.Thread(
            target=self._run, name=f"ai-mode-worker-{index}", daemon=True
        )
        self._thread.start()

    def snapshot(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "busy": bool(self._busy),
            "task": (self._task or "")[:80],
            "task_started": self._task_started,
            "done": self._done,
            "errors": self._errors,
            "last_duration_ms": self._last_duration_ms,
            "last_error": self._last_error,
            "last_error_at": self._last_error_at,
            "debug_port": 9224 + self.index,
            "profile": f".chrome-debug-profile-{self.index}",
            "has_engine": self._engine is not None,
            "browser_ready": bool(self._engine is not None and _is_ready(self._engine)),
        }

    def _run(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            fn, out, label = job
            self._busy = True
            self._task = label or ""
            self._task_started = time.time()
            t0 = time.time()
            try:
                if self._engine is None:
                    self._engine = self._factory(self.index)
                    try:
                        self._engine.worker_index = self.index
                    except Exception:
                        pass
                result = fn(self._engine)
                if inspect.isgenerator(result):
                    for item in result:
                        out.put((_ITEM, item))
                    out.put((_OK, None))
                else:
                    out.put((_OK, result))
                self._done += 1
            except BaseException as exc:  # noqa: BLE001 - re-raised in caller
                self._errors += 1
                self._last_error = f"{type(exc).__name__}: {exc}"[:300]
                self._last_error_at = time.time()
                out.put((_ERROR, exc))
            finally:
                self._busy = False
                self._last_duration_ms = round((time.time() - t0) * 1000.0, 1)
                out.put((_END, None))

    def shutdown(self, timeout: float = 10.0) -> None:
        if not self._thread.is_alive():
            return
        if self._engine is not None:
            try:
                self.call(lambda eng: eng.close_browser(), label="shutdown")
            except Exception:
                pass
        self._jobs.put(None)
        self._thread.join(timeout=timeout)

    def reset_browser(self, label: str = "restart worker") -> bool:
        if self._engine is None:
            return False
        return bool(self.call(lambda eng: eng.reset_browser(), label=label))

    def call(self, fn: Callable[[Any], Any], label: str = ""):
        out: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self._jobs.put((fn, out, label))
        while True:
            kind, payload = out.get()
            if kind == _END:
                break
            if kind == _ERROR:
                raise payload
            if kind == _OK:
                return payload
        raise RuntimeError("worker ended without a result")

    def stream_call(self, fn: Callable[[Any], Iterator[Any]], label: str = ""):
        out: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self._jobs.put((fn, out, label))
        while True:
            kind, payload = out.get()
            if kind == _END:
                break
            if kind == _ERROR:
                raise payload
            if kind == _ITEM:
                yield payload
