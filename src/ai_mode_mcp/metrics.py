"""Lightweight in-process request metrics for the admin dashboard."""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any


class Metrics:
    def __init__(self, recent: int = 200):
        self._lock = threading.Lock()
        self.started_at = time.time()
        self.total = 0
        self.ok = 0
        self.errors = 0
        self.by_status: dict[str, int] = {}
        self.by_path: dict[str, int] = {}
        self.recent: deque[dict[str, Any]] = deque(maxlen=recent)
        self._dur_sum = 0.0
        self._dur_n = 0

    def record(
        self,
        *,
        method: str,
        path: str,
        status: int,
        duration_ms: float,
        ip: str = "",
        key: str = "",
    ) -> None:
        with self._lock:
            self.total += 1
            if status < 400:
                self.ok += 1
            else:
                self.errors += 1
            self.by_status[str(status)] = self.by_status.get(str(status), 0) + 1
            self.by_path[path] = self.by_path.get(path, 0) + 1
            self._dur_sum += duration_ms
            self._dur_n += 1
            self.recent.appendleft(
                {
                    "ts": time.time(),
                    "method": method,
                    "path": path,
                    "status": status,
                    "ms": round(duration_ms, 1),
                    "ip": ip,
                    "key": key,
                }
            )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "started_at": self.started_at,
                "total": self.total,
                "ok": self.ok,
                "errors": self.errors,
                "avg_ms": round(self._dur_sum / self._dur_n, 1) if self._dur_n else 0.0,
                "by_status": dict(self.by_status),
                "by_path": dict(self.by_path),
                "recent": list(self.recent)[:100],
            }


METRICS = Metrics()
