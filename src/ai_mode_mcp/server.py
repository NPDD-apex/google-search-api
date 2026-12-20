"""FastAPI HTTP gateway for the Google AI Mode engine."""

from __future__ import annotations

import hmac
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterator
import uuid

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .browser import BrowserLaunchError
from .config import load_config
from .engine import AIEngine, BlockedError, BootstrapError, SoftBlockedError
from .models import (
    AIError,
    CookieExpiredError,
    IncompleteAnswerError,
    RateLimitError,
    SearchResult,
)
from .worker_pool import WorkerBusyError
from .workbench import (
    MAX_WORKERS,
    CooldownError,
    WorkbenchRuntime,
    register_admin_routes,
)

try:
    import uvicorn
except ImportError:  # pragma: no cover
    uvicorn = None  # type: ignore[assignment]

MODEL_ID = "google-search-api"
DEFAULT_HOST = "www.google.com"
DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 8080

_DEFAULT_SETTINGS: dict[str, Any] = {
    "cookie_file": "cookies.json",
    "proxy": None,
    "host": DEFAULT_HOST,
    "thread_store": None,
    "verbose": False,
    "hl": None,
    "bind_host": DEFAULT_BIND_HOST,
    "port": DEFAULT_PORT,
    "workers": 1,
    "api_keys": [],
}

_CHUNK_MIN = 16
_CHUNK_MAX = 32


class _APIError(Exception):
    """Internal exception rendered as an OpenAI-style JSON error response."""

    def __init__(
        self,
        status_code: int,
        error_type: str,
        code: str,
        message: str,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.code = code
        self.message = message


def _copy_settings(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Return an isolated settings dict with built-in defaults for omitted keys."""
    source = load_config() if settings is None else settings
    merged: dict[str, Any] = {
        k: (list(v) if isinstance(v, list) else v)
        for k, v in _DEFAULT_SETTINGS.items()
    }
    for key, value in source.items():
        merged[key] = list(value) if isinstance(value, list) else value
    return merged


def _collect_api_keys(cfg: dict[str, Any]) -> list[str]:
    """Collect deduplicated API keys from settings and AI_MODE_API_KEYS, keeping order."""
    keys: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        if raw is None:
            return
        text = str(raw).strip()
        if text and text not in seen:
            seen.add(text)
            keys.append(text)

    configured = cfg.get("api_keys")
    if isinstance(configured, str):
        for part in configured.split(","):
            _add(part)
    elif isinstance(configured, (list, tuple)):
        for item in configured:
            _add(item)

    env_raw = os.environ.get("AI_MODE_API_KEYS") or ""
    for part in env_raw.split(","):
        _add(part)

    return keys


def _default_engine_factory(cfg: dict[str, Any], worker_index: int | None = None) -> AIEngine:
    """Construct the default AIEngine using a per-worker thread store under data/."""
    env_data_dir = (os.environ.get("AI_MODE_DATA_DIR") or "").strip()
    data_dir = (
        Path(env_data_dir).expanduser()
        if env_data_dir
        else (Path.cwd() / "data")
    )
    data_dir.mkdir(parents=True, exist_ok=True)
    thread_store = data_dir / (
        f"threads-{worker_index}.json" if worker_index is not None else "threads.json"
    )

    return AIEngine(
        cookie_file=cfg.get("cookie_file") or "cookies.json",
        verbose=bool(cfg.get("verbose", False)),
        proxy=cfg.get("proxy"),
        host=cfg.get("host"),
        hl=cfg.get("hl"),
        thread_store=thread_store,
    )


def _map_engine_exception(exc: Exception) -> _APIError:
    """Translate an engine exception into the documented HTTP/OpenAI error."""
    message = str(exc).strip()
    if isinstance(exc, CookieExpiredError):
        return _APIError(
            401,
            "authentication_error",
            "cookie_expired",
            message or "Authentication cookies expired",
        )
    if isinstance(exc, BlockedError):
        return _APIError(
            403,
            "upstream_error",
            "blocked",
            message or "Request blocked by upstream",
        )
    if isinstance(exc, IncompleteAnswerError):
        return _APIError(
            502,
            "upstream_error",
            "incomplete_answer",
            message or "Upstream returned an incomplete answer",
        )
    if isinstance(exc, RateLimitError):
        return _APIError(
            429,
            "rate_limit_error",
            "rate_limit",
            message or "Rate limited by upstream",
        )
    if isinstance(exc, BootstrapError):
        return _APIError(
            502,
            "upstream_error",
            "bootstrap_tokens",
            message or "Failed to extract bootstrap tokens",
        )
    if isinstance(exc, SoftBlockedError):
        return _APIError(
            503,
            "upstream_error",
            "soft_block",
            message or "Soft-blocked by upstream",
        )
    if isinstance(exc, BrowserLaunchError):
        return _APIError(
            503,
            "upstream_error",
            "browser_unavailable",
            message or "Browser is unavailable",
        )
    if isinstance(exc, AIError):
        return _APIError(
            502,
            "upstream_error",
            "upstream_error",
            message or "Upstream AI error",
        )
    return _APIError(
        502,
        "upstream_error",
        "upstream_error",
        message or "Upstream engine error",
    )


def _extract_content_text(content: Any) -> str | None:
    """Extract text from a message content field (string or list of text parts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                return None
            if item.get("type") == "text":
                text = item.get("text")
                if not isinstance(text, str):
                    return None
                parts.append(text)
        return "".join(parts)
    return None


def _parse_chat_messages(
    raw_messages: Any,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Validate chat completion messages and return (prompt, user_text, normalized_messages)."""
    invalid_msg_error = _APIError(
        400,
        "invalid_request_error",
        "invalid_messages",
        "messages must contain a non-empty user message",
    )
    if not isinstance(raw_messages, list) or not raw_messages:
        raise invalid_msg_error

    system_parts: list[str] = []
    normalized: list[dict[str, Any]] = []
    last_user_text: str | None = None

    for item in raw_messages:
        if not isinstance(item, dict):
            raise invalid_msg_error
        raw_role = item.get("role")
        if not isinstance(raw_role, str) or not raw_role.strip():
            raise invalid_msg_error
        role = raw_role.strip().lower()

        text = _extract_content_text(item.get("content"))
        if text is None:
            raise invalid_msg_error

        if isinstance(item.get("content"), str):
            normalized.append(item)
        else:
            copied = dict(item)
            copied["content"] = text
            normalized.append(copied)

        if role == "system":
            if text:
                system_parts.append(text)
        elif role == "user":
            last_user_text = text

    if last_user_text is None or not last_user_text.strip():
        raise invalid_msg_error

    system_text = "\n".join(system_parts)
    prompt = f"{system_text}\n\n{last_user_text}" if system_text else last_user_text
    return prompt, last_user_text, normalized


def _chunk_text(
    text: str,
    *,
    min_size: int = _CHUNK_MIN,
    max_size: int = _CHUNK_MAX,
) -> list[str]:
    """Split text into 16-32 char chunks preferring newline then whitespace boundaries."""
    if not text:
        return []

    chunks: list[str] = []
    pos = 0
    total = len(text)

    while pos < total:
        remaining = total - pos
        if remaining <= max_size:
            chunks.append(text[pos:])
            break

        window_start = pos + min_size - 1
        window_end = pos + max_size - 1

        split_at: int | None = None
        for idx in range(window_end, window_start - 1, -1):
            if text[idx] == "\n":
                split_at = idx + 1
                break

        if split_at is None:
            for idx in range(window_end, window_start - 1, -1):
                if text[idx].isspace():
                    split_at = idx + 1
                    break

        if split_at is None:
            split_at = pos + max_size

        chunks.append(text[pos:split_at])
        pos = split_at

    return chunks


def _serialize_citations(raw_citations: Any) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    if not raw_citations:
        return serialized
    for item in raw_citations:
        if isinstance(item, dict):
            serialized.append(
                {
                    "index": item.get("index"),
                    "url": item.get("url"),
                    "title": item.get("title"),
                }
            )
        else:
            serialized.append(
                {
                    "index": getattr(item, "index", None),
                    "url": getattr(item, "url", None),
                    "title": getattr(item, "title", None),
                }
            )
    return serialized


def _format_chat_result(result: SearchResult | Any) -> dict[str, Any]:
    return {
        "content": str(getattr(result, "content", "") or ""),
        "citations": _serialize_citations(getattr(result, "citations", None)),
        "images": list(getattr(result, "images", None) or []),
        "follow_up_questions": list(
            getattr(result, "follow_up_questions", None) or []
        ),
        "thread_id": getattr(result, "thread_id", None),
        "mstk": getattr(result, "mstk", None),
    }


async def _parse_json_object(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception:
        raise _APIError(
            400,
            "invalid_request_error",
            "invalid_request",
            "Request body must be valid JSON",
        )
    if not isinstance(payload, dict):
        raise _APIError(
            400,
            "invalid_request_error",
            "invalid_request",
            "Request body must be a JSON object",
        )
    return payload


def create_app(
    *,
    engine_factory: Callable[[dict[str, Any]], Any] | None = None,
    settings: dict[str, Any] | None = None,
    enable_workbench: bool | None = None,
    data_dir: str | Path | None = None,
    max_workers: int = MAX_WORKERS,
    worker_engine_factory: Callable[[int], Any] | None = None,
) -> FastAPI:
    """Build and configure the FastAPI gateway application.

    With no ``engine_factory`` (the production default) a :class:`WorkbenchRuntime`
    with a multi-worker browser pool and the admin console is created. Passing
    ``engine_factory`` keeps the lightweight single-engine mode used by unit tests;
    workbench mode can still be forced with ``enable_workbench=True``.
    """
    cfg = _copy_settings(settings)
    factory = engine_factory or _default_engine_factory
    if enable_workbench is None:
        enable_workbench = engine_factory is None

    runtime: WorkbenchRuntime | None = None
    if enable_workbench:
        if data_dir is not None:
            resolved_data_dir = Path(data_dir).expanduser()
        elif (os.environ.get("AI_MODE_DATA_DIR") or "").strip():
            resolved_data_dir = Path(os.environ["AI_MODE_DATA_DIR"]).expanduser()
        else:
            resolved_data_dir = Path.cwd() / "data"
        worker_factory = worker_engine_factory or (
            lambda index: _default_engine_factory(cfg, worker_index=index)
        )
        runtime = WorkbenchRuntime(
            cfg=cfg,
            engine_factory=worker_factory,
            data_dir=resolved_data_dir,
            max_workers=max_workers,
        )

    engine_lock = threading.Lock()
    engine_holder: dict[str, Any] = {"engine": None}

    app = FastAPI(title="Google AI Mode Gateway")
    app.state.settings = cfg
    app.state.runtime = runtime

    @app.exception_handler(_APIError)
    async def _handle_api_error(_request: Request, exc: _APIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "message": exc.message,
                    "type": exc.error_type,
                    "code": exc.code,
                }
            },
        )

    def _require_auth(request: Request) -> None:
        if runtime is not None:
            if not runtime.auth_required():
                return
            keys = runtime.all_active_keys()
        else:
            keys = _collect_api_keys(cfg)
            if not keys:
                return

        auth_header = request.headers.get("authorization") or ""
        parts = auth_header.split(" ", 1)
        token = (
            parts[1].strip()
            if len(parts) == 2 and parts[0].lower() == "bearer"
            else ""
        )

        matched = False
        if token:
            for candidate in keys:
                if hmac.compare_digest(token, candidate):
                    matched = True

        if not matched:
            raise _APIError(
                401,
                "authentication_error",
                "invalid_api_key",
                "Invalid API key",
            )

    def _run_with_engine(action: Callable[[Any], Any], label: str = "request") -> Any:
        if runtime is not None:
            try:
                return runtime.execute(action, label=label)
            except CooldownError as exc:
                raise _APIError(429, "rate_limit_error", "rate_limit", str(exc)) from exc
            except WorkerBusyError as exc:
                raise _APIError(
                    503, "upstream_error", "busy", str(exc) or "All workers are busy"
                ) from exc
            except _APIError:
                raise
            except Exception as exc:
                raise _map_engine_exception(exc) from exc

        with engine_lock:
            engine = engine_holder["engine"]
            if engine is None:
                try:
                    engine = factory(cfg)
                except Exception as exc:
                    raise _APIError(
                        503,
                        "upstream_error",
                        "engine_unavailable",
                        str(exc) or "Engine unavailable",
                    ) from exc
                engine_holder["engine"] = engine

            try:
                return action(engine)
            except _APIError:
                raise
            except Exception as exc:
                raise _map_engine_exception(exc) from exc

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "host": cfg.get("host") or DEFAULT_HOST,
            "proxy": bool(cfg.get("proxy")),
            "model": MODEL_ID,
        }

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/models", dependencies=[Depends(_require_auth)])
    def list_models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [
                {
                    "id": MODEL_ID,
                    "object": "model",
                    "created": 0,
                    "owned_by": "cleanroom",
                }
            ],
        }

    @app.post("/v1/chat/completions", dependencies=[Depends(_require_auth)])
    async def chat_completions(request: Request) -> Any:
        body = await _parse_json_object(request)
        prompt, user_text, normalized_messages = _parse_chat_messages(
            body.get("messages")
        )

        raw_model = body.get("model")
        model = (
            raw_model.strip()
            if isinstance(raw_model, str) and raw_model.strip()
            else MODEL_ID
        )
        stream = bool(body.get("stream", False))

        def _execute(engine: Any) -> Any:
            thread_id: str | None = None
            try:
                resolver = getattr(engine, "resolve_thread_from_messages", None)
                if callable(resolver):
                    thread_id = resolver(normalized_messages)
            except Exception:
                thread_id = None
            return engine.chat(prompt, thread_id=thread_id, memory_key=user_text)

        result = _run_with_engine(_execute)
        content = str(getattr(result, "content", "") or "")

        completion_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())

        if stream:

            def _event_stream() -> Iterator[str]:
                role_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant"},
                            "finish_reason": None,
                        }
                    ],
                }
                yield f"data: {json.dumps(role_chunk, ensure_ascii=False)}\n\n"

                for piece in _chunk_text(content):
                    content_chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": piece},
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(content_chunk, ensure_ascii=False)}\n\n"

                finish_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {},
                            "finish_reason": "stop",
                        }
                    ],
                }
                yield f"data: {json.dumps(finish_chunk, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(
                _event_stream(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                },
            )

        prompt_tokens = len(prompt) // 4
        completion_tokens = len(content) // 4
        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": content,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }

    @app.post("/v1/chat", dependencies=[Depends(_require_auth)])
    async def chat_endpoint(request: Request) -> dict[str, Any]:
        body = await _parse_json_object(request)
        raw_message = body.get("message")
        if not isinstance(raw_message, str) or not raw_message.strip():
            raise _APIError(
                400,
                "invalid_request_error",
                "invalid_request",
                "message must be a non-empty string",
            )

        raw_thread_id = body.get("thread_id")
        if raw_thread_id is not None and not isinstance(raw_thread_id, str):
            raise _APIError(
                400,
                "invalid_request_error",
                "invalid_request",
                "thread_id must be a string or null",
            )
        thread_id = raw_thread_id if raw_thread_id else None

        raw_mstk = body.get("mstk")
        if raw_mstk is not None and not isinstance(raw_mstk, str):
            raise _APIError(
                400,
                "invalid_request_error",
                "invalid_request",
                "mstk must be a string or null",
            )
        mstk = raw_mstk if raw_mstk else None

        result = _run_with_engine(
            lambda engine: engine.chat(
                raw_message, thread_id=thread_id, mstk=mstk
            )
        )
        return _format_chat_result(result)

    @app.get("/search", dependencies=[Depends(_require_auth)])
    def search_endpoint(q: str | None = None) -> dict[str, Any]:
        if not isinstance(q, str) or not q.strip():
            raise _APIError(
                400,
                "invalid_request_error",
                "invalid_request",
                "q query parameter must be non-empty",
            )

        result = _run_with_engine(
            lambda engine: engine.chat(q, thread_id=None, mstk=None)
        )
        return _format_chat_result(result)

    @app.post("/rotate", dependencies=[Depends(_require_auth)])
    def rotate_endpoint() -> dict[str, str]:
        with engine_lock:
            engine = engine_holder["engine"]
            if engine is not None:
                try:
                    engine.rotate_cookies()
                except Exception as exc:
                    raise _map_engine_exception(exc) from exc
        return {"status": "ok"}

    if runtime is not None:
        register_admin_routes(app, runtime)

        @app.middleware("http")
        async def _observe_requests(request: Request, call_next):
            started = time.perf_counter()
            response = await call_next(request)
            path = request.url.path
            if not path.startswith("/admin"):
                duration_ms = (time.perf_counter() - started) * 1000.0
                header = request.headers.get("authorization") or ""
                parts = header.split(" ", 1)
                token = (
                    parts[1].strip()
                    if len(parts) == 2 and parts[0].lower() == "bearer"
                    else ""
                )
                label = runtime.key_label(token) if token else ""
                ip = request.client.host if request.client else ""
                response.headers.setdefault("X-Content-Type-Options", "nosniff")
                runtime.metrics.record(
                    method=request.method,
                    path=path,
                    status=response.status_code,
                    duration_ms=duration_ms,
                    ip=ip,
                    key=label,
                )
                runtime.store.record_request(
                    {
                        "ts": time.time(),
                        "method": request.method,
                        "path": path,
                        "status": response.status_code,
                        "ms": round(duration_ms, 1),
                        "key": label,
                        "ip": ip,
                    }
                )
                if token and (path.startswith("/v1/") or path in ("/search", "/rotate")):
                    runtime.store.record_usage(token, response.status_code < 400)
            return response

        app.router.on_shutdown.append(runtime.pool.shutdown)

    return app


app = create_app()


def main() -> None:
    """Console entry point to launch the gateway with uvicorn."""
    cfg = load_config()
    bind_host = str(cfg.get("bind_host") or DEFAULT_BIND_HOST)
    port = int(cfg.get("port") or DEFAULT_PORT)
    google_host = str(cfg.get("host") or DEFAULT_HOST)
    config_path = cfg.get("_config_path")
    keys = _collect_api_keys(cfg)

    lines = ["Starting Google AI Mode Gateway"]
    if config_path:
        lines.append(f"  config: {config_path}")
    lines.append(f"  host: {google_host}")
    lines.append(f"  listen: {bind_host}:{port}")
    lines.append(f"  model: {MODEL_ID}")
    lines.append(f"  admin: http://{bind_host}:{port}/admin  (default admin / admin; change it in Settings)")
    lines.append(
        f"  api_keys: {'configured' if keys else 'not configured (open)'}"
    )
    print("\n".join(lines), flush=True)

    server_mod = uvicorn
    if server_mod is None:  # pragma: no cover
        import uvicorn as server_mod

    server_mod.run(app, host=bind_host, port=port, log_level="info")


__all__ = ["app", "create_app", "main"]


if __name__ == "__main__":
    main()
