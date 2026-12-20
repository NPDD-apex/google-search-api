"""Offline unit tests for ai_mode_mcp.server (FastAPI gateway)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from ai_mode_mcp import server
from ai_mode_mcp.browser import BrowserLaunchError
from ai_mode_mcp.engine import BlockedError, BootstrapError, SoftBlockedError
from ai_mode_mcp.models import (
    AIError,
    Citation,
    CookieExpiredError,
    IncompleteAnswerError,
    RateLimitError,
    SearchResult,
)


class FakeEngine:
    """In-memory test double implementing the engine interface used by server.py."""

    def __init__(
        self,
        *,
        content: str = "Cleanroom answer text for testing.",
        resolved_thread_id: str | None = "thread-resolved-1",
        resolve_error: Exception | None = None,
        chat_error: Exception | None = None,
        chat_delay: float = 0.0,
    ) -> None:
        self.content = content
        self.resolved_thread_id = resolved_thread_id
        self.resolve_error = resolve_error
        self.chat_error = chat_error
        self.chat_delay = chat_delay

        self.chat_calls: list[dict[str, Any]] = []
        self.resolve_calls: list[list[dict[str, Any]]] = []
        self.rotate_count = 0

        self._active = 0
        self.max_concurrent = 0
        self._guard = threading.Lock()

    def resolve_thread_from_messages(self, messages: list[dict[str, Any]]) -> str | None:
        self.resolve_calls.append(list(messages))
        if self.resolve_error is not None:
            raise self.resolve_error
        return self.resolved_thread_id

    def chat(
        self,
        message: str,
        *,
        thread_id: str | None = None,
        mstk: str | None = None,
        memory_key: str | None = None,
    ) -> SearchResult:
        with self._guard:
            self._active += 1
            if self._active > self.max_concurrent:
                self.max_concurrent = self._active
        try:
            if self.chat_delay > 0:
                time.sleep(self.chat_delay)
            self.chat_calls.append(
                {
                    "message": message,
                    "thread_id": thread_id,
                    "mstk": mstk,
                    "memory_key": memory_key,
                }
            )
            if self.chat_error is not None:
                raise self.chat_error
            return SearchResult(
                query=message,
                content=self.content,
                citations=[
                    Citation(
                        index=1,
                        url="https://example.org/doc",
                        title="Example Doc",
                    )
                ],
                images=["https://example.org/img.png"],
                follow_up_questions=["Tell me more?"],
                thread_id=thread_id or "tid-new-123",
                mstk=mstk or "mstk-token-456",
            )
        finally:
            with self._guard:
                self._active -= 1

    def rotate_cookies(self) -> None:
        self.rotate_count += 1


def _make_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings: dict[str, Any] | None = None,
    engine: FakeEngine | None = None,
    engine_factory: Any = None,
) -> tuple[TestClient, FakeEngine | None, list[dict[str, Any]]]:
    monkeypatch.delenv("AI_MODE_API_KEYS", raising=False)
    factory_calls: list[dict[str, Any]] = []

    if engine_factory is None:
        fake = engine or FakeEngine()

        def _factory(cfg: dict[str, Any]) -> FakeEngine:
            factory_calls.append(dict(cfg))
            return fake

        chosen_factory = _factory
    else:
        fake = engine
        chosen_factory = engine_factory

    app = server.create_app(
        settings={} if settings is None else settings,
        engine_factory=chosen_factory,
    )
    return TestClient(app), fake, factory_calls


def _parse_sse_events(body: str) -> tuple[list[dict[str, Any]], bool]:
    chunks: list[dict[str, Any]] = []
    saw_done = False
    for line in body.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[len("data: ") :]
        if payload == "[DONE]":
            saw_done = True
            continue
        chunks.append(json.loads(payload))
    return chunks, saw_done


# ---------------------------------------------------------------------------
# Health & Models & Lazy Initialization
# ---------------------------------------------------------------------------


def test_health_and_models_payloads_without_starting_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_settings = {
        "host": "www.google.co.jp",
        "proxy": "http://127.0.0.1:7890",
        "api_keys": [],
    }
    client, _fake, factory_calls = _make_client(monkeypatch, settings=raw_settings)

    # Mutating caller dict must not affect the stored copy inside create_app.
    raw_settings["host"] = "mutated.invalid"
    raw_settings["proxy"] = None

    resp_health = client.get("/health")
    assert resp_health.status_code == 200
    assert resp_health.json() == {
        "status": "ok",
        "host": "www.google.co.jp",
        "proxy": True,
        "model": "google-search-api",
    }

    resp_healthz = client.get("/healthz")
    assert resp_healthz.status_code == 200
    assert resp_healthz.json() == {"status": "ok"}

    resp_readyz = client.get("/readyz")
    assert resp_readyz.status_code == 200
    assert resp_readyz.json() == {"status": "ok"}

    resp_models = client.get("/v1/models")
    assert resp_models.status_code == 200
    assert resp_models.json() == {
        "object": "list",
        "data": [
            {
                "id": "google-search-api",
                "object": "model",
                "created": 0,
                "owned_by": "cleanroom",
            }
        ],
    }

    assert factory_calls == []


def test_health_proxy_false_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _fake, _ = _make_client(monkeypatch, settings={})
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {
        "status": "ok",
        "host": "www.google.com",
        "proxy": False,
        "model": "google-search-api",
    }


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


def test_auth_disabled_when_no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _fake, _ = _make_client(monkeypatch, settings={"api_keys": []})

    assert client.get("/v1/models").status_code == 200
    assert client.get("/search", params={"q": "hello"}).status_code == 200
    assert client.post("/v1/chat", json={"message": "hello"}).status_code == 200
    assert (
        client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hello"}]},
        ).status_code
        == 200
    )
    assert client.post("/rotate").status_code == 200


def test_auth_enforced_with_settings_and_env_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MODE_API_KEYS", " env-key-2 , shared-key , ")
    fake = FakeEngine()
    app = server.create_app(
        settings={"api_keys": ["settings-key-1", "shared-key"]},
        engine_factory=lambda _cfg: fake,
    )
    client = TestClient(app)

    # Health endpoints are always open even without Authorization header.
    assert client.get("/health").status_code == 200
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200

    expected_err = {
        "error": {
            "message": "Invalid API key",
            "type": "authentication_error",
            "code": "invalid_api_key",
        }
    }

    # Missing or wrong credentials -> 401 across all protected routes.
    for method, path, kwargs in (
        ("GET", "/v1/models", {}),
        ("POST", "/v1/chat/completions", {"json": {"messages": [{"role": "user", "content": "hi"}]}}),
        ("POST", "/v1/chat", {"json": {"message": "hi"}}),
        ("GET", "/search", {"params": {"q": "hi"}}),
        ("POST", "/rotate", {}),
    ):
        missing = client.request(method, path, **kwargs)
        assert missing.status_code == 401
        assert missing.json() == expected_err

        wrong = client.request(
            method,
            path,
            headers={"Authorization": "Bearer wrong-key"},
            **kwargs,
        )
        assert wrong.status_code == 401
        assert wrong.json() == expected_err

    # Valid keys from both settings and env succeed.
    assert (
        client.get(
            "/v1/models", headers={"Authorization": "Bearer settings-key-1"}
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/search",
            params={"q": "ping"},
            headers={"Authorization": "Bearer env-key-2"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/rotate", headers={"Authorization": "Bearer shared-key"}
        ).status_code
        == 200
    )


# ---------------------------------------------------------------------------
# /v1/chat/completions (non-stream and stream)
# ---------------------------------------------------------------------------


def test_chat_completions_non_stream_prompt_merging_and_thread_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeEngine(
        content="Here is the structured reply.",
        resolved_thread_id="thread-abc",
    )
    client, _, factory_calls = _make_client(monkeypatch, engine=fake)

    payload = {
        "model": "google-ai-mode",
        "stream": False,
        "response_format": {"type": "json_object"},
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": "System rule one."},
            {"role": "system", "content": "System rule two."},
            {"role": "user", "content": "Earlier question"},
            {"role": "assistant", "content": "Earlier answer"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Latest "},
                    {"type": "text", "text": "user question"},
                ],
            },
        ],
    }

    resp = client.post("/v1/chat/completions", json=payload)
    assert resp.status_code == 200
    data = resp.json()

    expected_prompt = "System rule one.\nSystem rule two.\n\nLatest user question"
    assert len(factory_calls) == 1
    assert len(fake.resolve_calls) == 1
    assert len(fake.chat_calls) == 1
    assert fake.chat_calls[0] == {
        "message": expected_prompt,
        "thread_id": "thread-abc",
        "mstk": None,
        "memory_key": "Latest user question",
    }

    assert data["id"].startswith("chatcmpl-")
    assert data["object"] == "chat.completion"
    assert isinstance(data["created"], int)
    assert data["model"] == "google-ai-mode"
    assert data["choices"] == [
        {
            "index": 0,
            "message": {
                "role": "assistant",
                "content": "Here is the structured reply.",
            },
            "finish_reason": "stop",
        }
    ]
    assert data["usage"] == {
        "prompt_tokens": len(expected_prompt) // 4,
        "completion_tokens": len("Here is the structured reply.") // 4,
        "total_tokens": (len(expected_prompt) // 4)
        + (len("Here is the structured reply.") // 4),
    }


def test_chat_completions_resolve_thread_exception_falls_back_to_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeEngine(
        content="Fallback worked",
        resolve_error=RuntimeError("corrupt thread index"),
    )
    client, _, _ = _make_client(monkeypatch, engine=fake)

    resp = client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "Hello"}]},
    )
    assert resp.status_code == 200
    assert fake.chat_calls[0]["thread_id"] is None
    assert resp.json()["model"] == "google-search-api"


@pytest.mark.parametrize(
    "bad_payload",
    [
        {},
        {"messages": []},
        {"messages": [{"role": "system", "content": "Only system"}]},
        {"messages": [{"role": "assistant", "content": "Only assistant"}]},
        {"messages": [{"role": "user", "content": "   "}]},
        {"messages": [{"role": "user", "content": [{"type": "text", "text": ""}]}]},
    ],
)
def test_chat_completions_validation_errors(
    monkeypatch: pytest.MonkeyPatch,
    bad_payload: dict[str, Any],
) -> None:
    client, fake, factory_calls = _make_client(monkeypatch)
    resp = client.post("/v1/chat/completions", json=bad_payload)
    assert resp.status_code == 400
    assert resp.json() == {
        "error": {
            "message": "messages must contain a non-empty user message",
            "type": "invalid_request_error",
            "code": "invalid_messages",
        }
    }
    assert factory_calls == []
    assert fake is not None and fake.chat_calls == []


def test_chat_completions_stream_sse_format_and_reconstruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_content = (
        "First line with several words for boundary splitting.\n"
        "Second line includes unicode: 你好世界 — café 🚀 and more words at the end."
    )
    fake = FakeEngine(content=long_content)
    client, _, _ = _make_client(monkeypatch, engine=fake)

    resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "custom-model",
            "stream": True,
            "messages": [{"role": "user", "content": "Stream this"}],
        },
    )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    assert resp.headers.get("cache-control") == "no-cache"
    assert resp.headers.get("x-accel-buffering") == "no"
    # ensure_ascii=False means raw UTF-8 characters appear in the SSE stream.
    assert "你好世界" in resp.text

    chunks, saw_done = _parse_sse_events(resp.text)
    assert saw_done is True
    assert len(chunks) >= 3

    # Shared metadata across all chunks.
    shared_id = chunks[0]["id"]
    shared_created = chunks[0]["created"]
    assert shared_id.startswith("chatcmpl-")
    for ch in chunks:
        assert ch["id"] == shared_id
        assert ch["created"] == shared_created
        assert ch["model"] == "custom-model"
        assert ch["object"] == "chat.completion.chunk"

    # Role chunk first.
    assert chunks[0]["choices"] == [
        {"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}
    ]

    # Finish chunk last.
    assert chunks[-1]["choices"] == [
        {"index": 0, "delta": {}, "finish_reason": "stop"}
    ]

    # Middle chunks reconstruct content verbatim.
    content_pieces = [ch["choices"][0]["delta"]["content"] for ch in chunks[1:-1]]
    assert all(ch["choices"][0]["finish_reason"] is None for ch in chunks[1:-1])
    assert "".join(content_pieces) == long_content


def test_chat_completions_stream_empty_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeEngine(content="")
    client, _, _ = _make_client(monkeypatch, engine=fake)

    resp = client.post(
        "/v1/chat/completions",
        json={
            "stream": True,
            "messages": [{"role": "user", "content": "Empty answer"}],
        },
    )
    assert resp.status_code == 200
    chunks, saw_done = _parse_sse_events(resp.text)
    assert saw_done is True
    assert len(chunks) == 2
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert chunks[1]["choices"][0]["delta"] == {}
    assert chunks[1]["choices"][0]["finish_reason"] == "stop"


# ---------------------------------------------------------------------------
# /v1/chat and /search
# ---------------------------------------------------------------------------


def test_v1_chat_and_search_shapes_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeEngine(content="Direct answer")
    client, _, _ = _make_client(monkeypatch, engine=fake)

    chat_resp = client.post(
        "/v1/chat",
        json={"message": "What is Python?", "thread_id": "t-1", "mstk": "m-1"},
    )
    assert chat_resp.status_code == 200
    expected_shape = {
        "content": "Direct answer",
        "citations": [
            {"index": 1, "url": "https://example.org/doc", "title": "Example Doc"}
        ],
        "images": ["https://example.org/img.png"],
        "follow_up_questions": ["Tell me more?"],
        "thread_id": "t-1",
        "mstk": "m-1",
    }
    assert chat_resp.json() == expected_shape
    assert fake.chat_calls[0] == {
        "message": "What is Python?",
        "thread_id": "t-1",
        "mstk": "m-1",
        "memory_key": None,
    }

    search_resp = client.get("/search", params={"q": "python release"})
    assert search_resp.status_code == 200
    assert search_resp.json() == {
        "content": "Direct answer",
        "citations": [
            {"index": 1, "url": "https://example.org/doc", "title": "Example Doc"}
        ],
        "images": ["https://example.org/img.png"],
        "follow_up_questions": ["Tell me more?"],
        "thread_id": "tid-new-123",
        "mstk": "mstk-token-456",
    }
    assert fake.chat_calls[1]["message"] == "python release"

    # Validation failures -> 400 OpenAI error.
    bad_chat = client.post("/v1/chat", json={"message": "   "})
    assert bad_chat.status_code == 400
    assert bad_chat.json()["error"]["type"] == "invalid_request_error"
    assert bad_chat.json()["error"]["code"] == "invalid_request"

    missing_q = client.get("/search")
    assert missing_q.status_code == 400
    assert missing_q.json()["error"]["type"] == "invalid_request_error"
    assert missing_q.json()["error"]["code"] == "invalid_request"

    blank_q = client.get("/search", params={"q": "  "})
    assert blank_q.status_code == 400
    assert blank_q.json()["error"]["code"] == "invalid_request"


# ---------------------------------------------------------------------------
# Error Mapping & Factory Failure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_type", "expected_code"),
    [
        (CookieExpiredError("expired cookies"), 401, "authentication_error", "cookie_expired"),
        (BlockedError("captcha hit"), 403, "upstream_error", "blocked"),
        (RateLimitError("slow down"), 429, "rate_limit_error", "rate_limit"),
        (IncompleteAnswerError("truncated fragment"), 502, "upstream_error", "incomplete_answer"),
        (BootstrapError("missing token"), 502, "upstream_error", "bootstrap_tokens"),
        (SoftBlockedError("SG_REL soft block"), 503, "upstream_error", "soft_block"),
        (BrowserLaunchError("chrome missing"), 503, "upstream_error", "browser_unavailable"),
        (AIError("generic ai failure"), 502, "upstream_error", "upstream_error"),
        (RuntimeError("unexpected crash"), 502, "upstream_error", "upstream_error"),
    ],
)
def test_error_mapping_all_rows(
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    expected_status: int,
    expected_type: str,
    expected_code: str,
) -> None:
    fake = FakeEngine(chat_error=exc)
    client, _, _ = _make_client(monkeypatch, engine=fake)

    for resp in (
        client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "trigger"}]},
        ),
        client.post("/v1/chat", json={"message": "trigger"}),
        client.get("/search", params={"q": "trigger"}),
    ):
        assert resp.status_code == expected_status
        body = resp.json()
        assert body == {
            "error": {
                "message": str(exc),
                "type": expected_type,
                "code": expected_code,
            }
        }
        assert "Traceback" not in resp.text


def test_engine_factory_raising_returns_503_engine_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    def _broken_factory(_cfg: dict[str, Any]) -> Any:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("cannot initialize engine")

    client, _, _ = _make_client(monkeypatch, engine_factory=_broken_factory)

    resp = client.post("/v1/chat", json={"message": "hello"})
    assert resp.status_code == 503
    assert resp.json() == {
        "error": {
            "message": "cannot initialize engine",
            "type": "upstream_error",
            "code": "engine_unavailable",
        }
    }
    assert attempts == 1


# ---------------------------------------------------------------------------
# /rotate & Locking & main()
# ---------------------------------------------------------------------------


def test_rotate_skips_creation_when_absent_and_calls_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeEngine()
    client, _, factory_calls = _make_client(monkeypatch, engine=fake)

    # Before any request creates the engine, /rotate does not construct it.
    first = client.post("/rotate")
    assert first.status_code == 200
    assert first.json() == {"status": "ok"}
    assert factory_calls == []
    assert fake.rotate_count == 0

    # Trigger lazy engine creation.
    assert client.get("/search", params={"q": "init"}).status_code == 200
    assert len(factory_calls) == 1

    # Now /rotate calls rotate_cookies() on the active engine.
    second = client.post("/rotate")
    assert second.status_code == 200
    assert second.json() == {"status": "ok"}
    assert fake.rotate_count == 1


def test_engine_access_is_serialized_with_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeEngine(chat_delay=0.05)
    client, _, _ = _make_client(monkeypatch, engine=fake)

    responses: list[int] = []

    def _worker(idx: int) -> None:
        resp = client.get("/search", params={"q": f"query-{idx}"})
        responses.append(resp.status_code)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert responses == [200, 200, 200]
    assert fake.max_concurrent == 1


def test_main_prints_banner_without_keys_and_invokes_uvicorn(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("AI_MODE_API_KEYS", raising=False)
    monkeypatch.setattr(
        server,
        "load_config",
        lambda: {
            "host": "www.google.com",
            "bind_host": "0.0.0.0",
            "port": 9123,
            "api_keys": ["super-secret-do-not-print"],
            "_config_path": "/tmp/ai-mode.config.json",
        },
    )

    recorded: dict[str, Any] = {}

    class _FakeUvicorn:
        @staticmethod
        def run(app_obj: Any, *, host: str, port: int, log_level: str) -> None:
            recorded["app"] = app_obj
            recorded["host"] = host
            recorded["port"] = port
            recorded["log_level"] = log_level

    monkeypatch.setattr(server, "uvicorn", _FakeUvicorn)

    server.main()

    out = capsys.readouterr().out
    assert "/tmp/ai-mode.config.json" in out
    assert "www.google.com" in out
    assert "0.0.0.0:9123" in out
    assert "google-search-api" in out
    assert "super-secret-do-not-print" not in out

    assert recorded == {
        "app": server.app,
        "host": "0.0.0.0",
        "port": 9123,
        "log_level": "info",
    }
