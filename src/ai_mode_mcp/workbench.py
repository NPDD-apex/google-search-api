"""Admin workbench runtime and routes (overview, workers, API keys, logs, settings).

The workbench coordinates the persistent gateway store, the API-key/session admin
authentication, request metrics and the multi-worker Chrome pool.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from .auth import AdminAuth
from .engine import BlockedError
from .metrics import Metrics
from .storage import GatewayStore
from .worker_pool import WorkerBusyError, WorkerPool

MAX_WORKERS = 10
DASHBOARD_PATH = Path(__file__).resolve().parent / "handlers" / "dashboard.html"


class WorkbenchError(Exception):
    """Error rendered as ``{"error": {"message", "code", ...}}``."""

    def __init__(self, status_code: int, message: str, code: str = "", **extra: Any) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code
        self.extra = extra


class CooldownError(RuntimeError):
    """Raised while the global CAPTCHA cooldown is active."""

    def __init__(self, remaining: float) -> None:
        super().__init__(f"Global cooldown active, retry in {remaining:.1f}s")
        self.remaining = remaining


def mask_key(key: str) -> str:
    if len(key) <= 10:
        return (key[:2] or "*") + "***"
    return key[:6] + "…" + key[-4:]


def _external_keys(cfg: dict[str, Any]) -> list[str]:
    """Keys supplied by config and environment (not the editable store)."""
    keys: list[str] = []

    def _add(raw: Any) -> None:
        text = str(raw or "").strip()
        if text and text not in keys:
            keys.append(text)

    configured = cfg.get("api_keys")
    if isinstance(configured, str):
        configured = configured.split(",")
    if isinstance(configured, (list, tuple)):
        for item in configured:
            _add(item)
    for part in (os.getenv("AI_MODE_API_KEYS") or "").split(","):
        _add(part)
    return keys


class WorkbenchRuntime:
    """Owns the pool, store, auth and metrics for the admin console."""

    def __init__(
        self,
        *,
        cfg: dict[str, Any],
        engine_factory: Callable[[int], Any],
        data_dir: str | Path,
        max_workers: int = MAX_WORKERS,
    ) -> None:
        self.cfg = cfg
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = GatewayStore(self.data_dir)
        self.store.trim_log()
        self.auth = AdminAuth(self.store, lambda: self.cfg)
        self.metrics = Metrics()
        self.max_workers = max(1, int(max_workers))
        self.started_at = time.time()

        saved = self.store.get_settings()
        requested = saved.get("workers") or cfg.get("workers") or 1
        try:
            size = max(1, min(int(requested), self.max_workers))
        except (TypeError, ValueError):
            size = 1
        self.pool = WorkerPool(size, self._engine_for, max_size=self.max_workers)
        self._engine_factory = engine_factory

        self._warming: set[int] = set()
        self._warm_lock = threading.Lock()
        self._pace_lock = threading.Lock()
        self._last_request = 0.0
        self.global_gap = self._read_nonneg(saved, "global_gap", 0.0)
        self.global_jitter = self._read_nonneg(saved, "global_jitter", 0.0)
        self.cooldown_seconds = max(1.0, self._read_nonneg(saved, "cooldown_seconds", 45.0))
        self.cooldown_until = 0.0

    @staticmethod
    def _read_nonneg(source: dict[str, Any], key: str, default: float) -> float:
        try:
            value = source.get(key, default)
            return max(0.0, float(default if value is None else value))
        except (TypeError, ValueError):
            return float(default)

    def _engine_for(self, index: int) -> Any:
        return self._engine_factory(index)

    # ------------------------------------------------------------------ pool
    def execute(self, action: Callable[[Any], Any], label: str = "request") -> Any:
        now = time.time()
        if self.cooldown_until > now:
            raise CooldownError(round(self.cooldown_until - now, 1))
        gap, jitter = self.global_gap, self.global_jitter
        if gap > 0 or jitter > 0:
            with self._pace_lock:
                wait = max(0.0, self._last_request + gap - time.time())
                if jitter > 0:
                    wait += random.uniform(0.0, jitter)
                if wait > 0:
                    time.sleep(wait)
                self._last_request = time.time()
        try:
            return self.pool.run(action, timeout=150, label=label)
        except BlockedError:
            self.cooldown_until = time.time() + self.cooldown_seconds
            raise

    def start_prewarm(self, indices: list[int]) -> list[int]:
        started: list[int] = []
        for index in indices:
            with self._warm_lock:
                if index in self._warming:
                    continue
                self._warming.add(index)
            started.append(index)

            def _warm(idx: int = index) -> None:
                try:
                    self.pool.run_on(idx, lambda eng: eng.warm_browser(), timeout=180, label="prewarm")
                except Exception:
                    pass
                finally:
                    with self._warm_lock:
                        self._warming.discard(idx)

            threading.Thread(target=_warm, name=f"ai-mode-prewarm-{index}", daemon=True).start()
        return started

    def clear_threads(self) -> None:
        for index in range(self.pool.size):
            try:
                self.pool.run_on(index, lambda eng: eng.clear_threads(), timeout=120, label="clear threads")
            except Exception:
                pass

    # -------------------------------------------------------------- API keys
    def external_keys(self) -> list[str]:
        return _external_keys(self.cfg)

    def auth_required(self) -> bool:
        """True when any key is configured, even if all stored keys are disabled."""
        return bool(self.external_keys() or self.store.list_keys())

    def all_active_keys(self) -> list[str]:
        keys = list(self.external_keys())
        for entry in self.store.list_keys():
            if entry.get("enabled", True):
                key = str(entry.get("key") or "")
                if key and key not in keys:
                    keys.append(key)
        return keys

    def key_label(self, token: str | None) -> str:
        if not token:
            return ""
        for entry in self.store.list_keys():
            if entry.get("key") == token:
                return str(entry.get("name") or mask_key(token))
        return mask_key(token)

    # --------------------------------------------------------------- snapshots
    def _threads_overview(self, limit: int = 12) -> tuple[int, list[dict[str, Any]]]:
        rows: list[dict[str, Any]] = []
        files = sorted(self.data_dir.glob("threads-*.json"))
        for path in files:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            threads = payload.get("threads") if isinstance(payload, dict) else None
            if not isinstance(threads, list):
                continue
            for item in threads:
                if not isinstance(item, dict):
                    continue
                rows.append(
                    {
                        "id": str(item.get("thread_id") or "")[:18],
                        "query": str(item.get("query") or "")[:80],
                        "updated_at": item.get("updated_at") or 0,
                    }
                )
        rows.sort(key=lambda row: -(row.get("updated_at") or 0))
        return len(rows), rows[:limit]

    def snapshot_state(self) -> dict[str, Any]:
        now = time.time()
        try:
            pool_snap: dict[str, Any] = self.pool.snapshot()
        except Exception as exc:  # pragma: no cover - defensive
            pool_snap = {"error": str(exc), "size": 0, "free": [], "waiting": 0, "workers": []}
        with self._warm_lock:
            pool_snap["warming"] = sorted(self._warming)
        thread_count, threads = self._threads_overview()
        keys_view = []
        for entry in self.store.list_keys():
            keys_view.append(
                {
                    "id": entry.get("id"),
                    "name": entry.get("name") or "",
                    "key": entry.get("key") or "",
                    "masked": mask_key(str(entry.get("key") or "")),
                    "enabled": bool(entry.get("enabled", True)),
                    "requests": int(entry.get("requests") or 0),
                    "errors": int(entry.get("errors") or 0),
                    "created_at": entry.get("created_at") or 0,
                    "last_used": entry.get("last_used") or 0,
                }
            )
        settings = self.store.get_settings()
        metrics_snapshot = self.metrics.snapshot()
        return {
            "now": now,
            "service": {
                "uptime_s": round(now - self.started_at),
                "bind": f"{self.cfg.get('bind_host')}:{self.cfg.get('port')}",
                "host": self.cfg.get("host"),
                "proxy": bool(self.cfg.get("proxy")),
                "workers": pool_snap.get("size", 0),
                "max_workers": self.max_workers,
                "global_gap": self.global_gap,
                "global_jitter": self.global_jitter,
                "cooldown_remaining": max(0.0, round(self.cooldown_until - now, 1)),
                "thread_count": thread_count,
            },
            "metrics": metrics_snapshot,
            "pool": pool_snap,
            "threads": threads,
            "keys": {"list": keys_view, "env_count": len(self.external_keys())},
            "requests": self.store.recent_requests(200),
            "settings": {
                "admin_username": self.auth.creds()[0],
                "global_gap": self.global_gap,
                "global_jitter": self.global_jitter,
                "cooldown_seconds": self.cooldown_seconds,
                "workers": pool_snap.get("size", 0),
            },
        }


# --------------------------------------------------------------------- routes
async def _json_body(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception as exc:
        raise WorkbenchError(400, "Request body must be valid JSON", "invalid_request") from exc
    if not isinstance(payload, dict):
        raise WorkbenchError(400, "Request body must be a JSON object", "invalid_request")
    return payload


def _flag(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def register_admin_routes(app: FastAPI, runtime: WorkbenchRuntime) -> None:
    """Attach the dashboard page and ``/admin/api/*`` endpoints to ``app``."""

    @app.exception_handler(WorkbenchError)
    async def _handle_workbench_error(_request: Request, exc: WorkbenchError) -> JSONResponse:
        error: dict[str, Any] = {"message": exc.message}
        if exc.code:
            error["code"] = exc.code
        error.update(exc.extra)
        return JSONResponse(status_code=exc.status_code, content={"error": error})

    def _bearer(request: Request) -> str:
        header = request.headers.get("authorization") or ""
        parts = header.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
        return ""

    def _require_admin(request: Request) -> None:
        token = request.cookies.get("gaim_admin")
        if token and runtime.auth.check(token):
            return
        bearer = _bearer(request)
        if bearer:
            for key in runtime.all_active_keys():
                if key == bearer:
                    return
        raise WorkbenchError(401, "Authentication required", "admin_auth")

    @app.get("/admin", include_in_schema=False)
    def admin_page() -> HTMLResponse:
        try:
            html = DASHBOARD_PATH.read_text(encoding="utf-8")
        except Exception:
            html = "<h1>dashboard.html not found</h1>"
        return HTMLResponse(html)

    @app.post("/admin/api/login")
    async def admin_login(request: Request) -> JSONResponse:
        body = await _json_body(request)
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        token = runtime.auth.login(username, password)
        if not token:
            return JSONResponse(
                status_code=401, content={"error": {"message": "用户名或密码错误"}}
            )
        response = JSONResponse({"status": "ok"})
        response.set_cookie(
            "gaim_admin", token, httponly=True, samesite="lax", max_age=12 * 3600, path="/"
        )
        return response

    @app.post("/admin/api/logout")
    def admin_logout(request: Request) -> JSONResponse:
        runtime.auth.logout(request.cookies.get("gaim_admin"))
        response = JSONResponse({"status": "ok"})
        response.delete_cookie("gaim_admin", path="/")
        return response

    @app.get("/admin/api/state")
    def admin_state(request: Request) -> dict[str, Any]:
        _require_admin(request)
        return runtime.snapshot_state()

    @app.post("/admin/api/keys")
    async def admin_add_key(request: Request) -> dict[str, Any]:
        _require_admin(request)
        body = await _json_body(request)
        name = str(body.get("name") or "").strip()
        key = str(body.get("key") or "").strip()
        if key and runtime.store.find_key(key):
            raise WorkbenchError(400, "key already exists", "duplicate_key")
        if key and key in runtime.external_keys():
            raise WorkbenchError(400, "key already exists in config/environment", "duplicate_key")
        entry = runtime.store.add_key(name, key or None)
        return {"status": "ok", "id": entry["id"], "key": entry["key"]}

    @app.post("/admin/api/keys/remove")
    async def admin_remove_key(request: Request) -> dict[str, str]:
        _require_admin(request)
        body = await _json_body(request)
        key_id = body.get("id")
        index = body.get("index")
        entry = None
        if key_id:
            entry = next((k for k in runtime.store.list_keys() if k.get("id") == key_id), None)
        elif isinstance(index, int):
            entries = runtime.store.list_keys()
            if 0 <= index < len(entries):
                entry = entries[index]
        if not entry:
            raise WorkbenchError(404, "key not found", "not_found")
        runtime.store.remove_key(str(entry["id"]))
        return {"status": "ok"}

    @app.post("/admin/api/keys/update")
    async def admin_update_key(request: Request) -> dict[str, str]:
        _require_admin(request)
        body = await _json_body(request)
        key_id = str(body.get("id") or "")
        fields: dict[str, Any] = {}
        if "name" in body and body.get("name") is not None:
            fields["name"] = str(body.get("name")).strip()
        if "enabled" in body and body.get("enabled") is not None:
            fields["enabled"] = bool(body.get("enabled"))
        if not fields:
            raise WorkbenchError(400, "no fields", "bad_request")
        entry = runtime.store.update_key(key_id, **fields)
        if not entry:
            raise WorkbenchError(404, "key not found", "not_found")
        return {"status": "ok"}

    @app.post("/admin/api/settings")
    async def admin_save_settings(request: Request) -> dict[str, str]:
        _require_admin(request)
        body = await _json_body(request)
        patch: dict[str, Any] = {}
        if body.get("global_gap") is not None:
            try:
                patch["global_gap"] = max(0.0, float(body["global_gap"]))
            except (TypeError, ValueError) as exc:
                raise WorkbenchError(400, "global_gap must be a number", "bad_request") from exc
            runtime.global_gap = patch["global_gap"]
        if body.get("global_jitter") is not None:
            try:
                patch["global_jitter"] = max(0.0, float(body["global_jitter"]))
            except (TypeError, ValueError) as exc:
                raise WorkbenchError(400, "global_jitter must be a number", "bad_request") from exc
            runtime.global_jitter = patch["global_jitter"]
        if body.get("cooldown_seconds") is not None:
            try:
                patch["cooldown_seconds"] = max(1.0, float(body["cooldown_seconds"]))
            except (TypeError, ValueError) as exc:
                raise WorkbenchError(400, "cooldown_seconds must be a number", "bad_request") from exc
            runtime.cooldown_seconds = patch["cooldown_seconds"]
        if isinstance(body.get("admin_username"), str) and body["admin_username"].strip():
            patch["admin_username"] = body["admin_username"].strip()
        if isinstance(body.get("admin_password"), str) and body["admin_password"]:
            patch["admin_password"] = body["admin_password"]
        if patch:
            runtime.store.update_settings(patch)
        return {"status": "ok"}

    @app.post("/admin/api/workers/scale")
    async def admin_scale_workers(request: Request) -> dict[str, Any]:
        _require_admin(request)
        body = await _json_body(request)
        try:
            size = int(body.get("size"))
        except (TypeError, ValueError) as exc:
            raise WorkbenchError(400, "size must be an integer", "bad_worker_size") from exc
        pool = runtime.pool
        if size < 1 or size > pool.max_size:
            raise WorkbenchError(
                400,
                f"Worker 数量必须在 1–{pool.max_size} 之间",
                "bad_worker_size",
            )
        try:
            result = pool.resize(size)
        except WorkerBusyError as exc:
            busy = ", ".join(str(i) for i in exc.busy)
            raise WorkbenchError(
                409,
                f"Worker {busy} 正在处理请求，请等待空闲后再缩容",
                "worker_busy",
                busy=exc.busy,
            ) from exc
        runtime.store.update_settings({"workers": result["size"]})
        started: list[int] = []
        if _flag(body.get("prewarm")) and result.get("added"):
            started = runtime.start_prewarm(list(result["added"]))
        if result.get("removed"):
            with runtime._warm_lock:
                runtime._warming.difference_update(result["removed"])
        return {"status": "ok", **result, "prewarm_started": started}

    @app.post("/admin/api/workers/restart")
    async def admin_restart_worker(request: Request) -> dict[str, Any]:
        _require_admin(request)
        body = await _json_body(request)
        try:
            index = int(body.get("index"))
        except (TypeError, ValueError) as exc:
            raise WorkbenchError(400, "index must be an integer", "bad_request") from exc
        pool = runtime.pool
        if index < 0 or index >= pool.size:
            raise WorkbenchError(404, "worker not found", "not_found")
        try:
            ready = pool.reset_worker(index)
        except WorkerBusyError as exc:
            raise WorkbenchError(
                409,
                f"Worker {exc.busy[0]} 正在处理请求，请等待空闲后再重启",
                "worker_busy",
                busy=exc.busy,
            ) from exc
        started = runtime.start_prewarm([index]) if _flag(body.get("prewarm")) else []
        return {
            "status": "ok",
            "index": index,
            "browser_ready": ready,
            "prewarm_started": started,
        }

    @app.post("/admin/api/workers/prewarm")
    async def admin_prewarm_workers(request: Request) -> dict[str, Any]:
        _require_admin(request)
        body = await _json_body(request)
        pool = runtime.pool
        snap = pool.snapshot()
        free = set(snap.get("free") or [])
        raw_index = body.get("index")
        if raw_index is not None:
            try:
                index = int(raw_index)
            except (TypeError, ValueError) as exc:
                raise WorkbenchError(400, "index must be an integer", "bad_request") from exc
            if index < 0 or index >= pool.size:
                raise WorkbenchError(404, "worker not found", "not_found")
            if index not in free:
                raise WorkbenchError(
                    409,
                    f"Worker {index} 正在处理请求，请等待空闲后再预热",
                    "worker_busy",
                    busy=[index],
                )
            targets = [index]
        else:
            targets = [
                int(worker["index"])
                for worker in snap.get("workers", [])
                if worker.get("index") in free and not worker.get("browser_ready")
            ]
        started = runtime.start_prewarm(targets)
        return {"status": "ok", "started": started}

    @app.post("/admin/api/threads/clear")
    def admin_clear_threads(request: Request) -> dict[str, str]:
        _require_admin(request)
        runtime.clear_threads()
        return {"status": "ok"}


__all__ = [
    "CooldownError",
    "MAX_WORKERS",
    "WorkbenchError",
    "WorkbenchRuntime",
    "mask_key",
    "register_admin_routes",
]
