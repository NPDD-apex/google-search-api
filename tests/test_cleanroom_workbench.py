"""Integration tests for the admin workbench: auth, keys, settings, workers, logs."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ai_mode_mcp import server as server_module
from ai_mode_mcp.engine import BlockedError
from ai_mode_mcp.models import SearchResult


class FakeEngine:
    """Offline stand-in for AIEngine used by the worker pool."""

    def __init__(self, index: int, data_dir: Path) -> None:
        self.index = index
        self.data_dir = data_dir
        self.ready = False
        self.warm_calls = 0
        self.cleared = 0
        self.mode = "ok"
        self.gate: threading.Event | None = None

    def chat(self, message, *, thread_id=None, mstk=None, memory_key=None):
        if self.gate is not None:
            self.gate.wait(5)
        if self.mode == "blocked":
            raise BlockedError("Google returned a CAPTCHA page")
        return SearchResult(
            query=message,
            content=f"answer from worker {self.index}: {message}",
            thread_id="tid-fake",
            mstk="mstk-fake",
            messages=[],
        )

    def resolve_thread_from_messages(self, messages):
        return None

    def warm_browser(self):
        time.sleep(0.02)
        self.warm_calls += 1
        self.ready = True
        return True

    def browser_ready(self):
        return self.ready

    def reset_browser(self):
        self.ready = False
        return False

    def close_browser(self):
        self.ready = False

    def clear_threads(self):
        self.cleared += 1
        path = self.data_dir / f"threads-{self.index}.json"
        path.write_text(json.dumps({"version": 1, "threads": []}), encoding="utf-8")

    def rotate_cookies(self):
        return None


def make_app(tmp_path: Path, **overrides):
    base = {
        "cookie_file": "cookies.json",
        "proxy": None,
        "host": "www.google.com",
        "verbose": False,
        "hl": None,
        "bind_host": "127.0.0.1",
        "port": 18080,
        "workers": 2,
        "api_keys": [],
    }
    base.update(overrides)
    data_dir = tmp_path / "data"
    created: dict[int, FakeEngine] = {}

    def factory(index: int):
        engine = FakeEngine(index, data_dir)
        created[index] = engine
        return engine

    app = server_module.create_app(
        settings=base,
        enable_workbench=True,
        data_dir=data_dir,
        max_workers=int(overrides.get("max_workers", 4)),
        worker_engine_factory=factory,
    )
    return app, created


def login(client: TestClient, username: str = "admin", password: str = "admin"):
    response = client.post(
        "/admin/api/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return response


def wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("condition was not met in time")


def test_admin_page_login_and_state_shape(tmp_path):
    app, _ = make_app(tmp_path, workers=2)
    with TestClient(app) as client:
        page = client.get("/admin")
        assert page.status_code == 200
        assert 'id="workerSize"' in page.text
        assert "Google Search API" in page.text
        assert client.get("/admin/api/state").status_code == 401
        assert (
            client.post(
                "/admin/api/login", json={"username": "admin", "password": "wrong"}
            ).status_code
            == 401
        )
        login(client)
        state = client.get("/admin/api/state").json()
        assert state["service"]["workers"] == 2
        assert state["service"]["max_workers"] == 4
        assert state["service"]["bind"] == "127.0.0.1:18080"
        assert state["pool"]["size"] == 2
        assert len(state["pool"]["workers"]) == 2
        assert state["pool"]["warming"] == []
        assert state["settings"]["admin_username"] == "admin"
        assert state["settings"]["cooldown_seconds"] == 45.0
        assert state["keys"] == {"list": [], "env_count": 0}
        assert state["requests"] == []
        assert state["metrics"]["total"] == 0
        assert state["threads"] == []
        assert client.post("/admin/api/logout").status_code == 200
        assert client.get("/admin/api/state").status_code == 401


def test_api_keys_lifecycle_and_bearer_auth(tmp_path):
    app, _ = make_app(tmp_path)
    with TestClient(app) as admin:
        login(admin)
        created = admin.post("/admin/api/keys", json={"name": "emp", "key": ""}).json()
        key = created["key"]
        assert key.startswith("sk-aimode-")
        assert (
            admin.post("/admin/api/keys", json={"name": "dup", "key": key}).status_code
            == 400
        )
        assert admin.post("/admin/api/keys/update", json={"id": created["id"]}).status_code == 400

        state = admin.get("/admin/api/state").json()
        entry = state["keys"]["list"][0]
        assert entry["name"] == "emp" and entry["enabled"] is True
        assert entry["key"] == key and entry["masked"] != key

        with TestClient(app) as anon:
            assert anon.get("/v1/models").status_code == 401
            bad = anon.get("/v1/models", headers={"Authorization": "Bearer nope"})
            assert bad.status_code == 401 and bad.json()["error"]["code"] == "invalid_api_key"
            ok = anon.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
            assert ok.status_code == 200
            assert anon.get("/health").status_code == 200

            admin.post(
                "/admin/api/keys/update",
                json={"id": created["id"], "enabled": False, "name": "renamed"},
            )
            assert anon.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code == 401
            # Disabled keys must not silently turn the API into open access.
            assert anon.get("/v1/models").status_code == 401
            entry = admin.get("/admin/api/state").json()["keys"]["list"][0]
            assert entry["name"] == "renamed" and entry["enabled"] is False

            admin.post("/admin/api/keys/update", json={"id": created["id"], "enabled": True})
            assert anon.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code == 200

            assert admin.post("/admin/api/keys/remove", json={"id": "missing"}).status_code == 404
            assert admin.post("/admin/api/keys/remove", json={"id": created["id"]}).status_code == 200
            # No key of any kind remains -> open access again.
            assert anon.get("/v1/models").status_code == 200
            assert admin.get("/admin/api/state").json()["keys"]["list"] == []


def test_settings_persist_throttle_and_admin_password(tmp_path):
    app, _ = make_app(tmp_path)
    with TestClient(app) as client:
        login(client)
        response = client.post(
            "/admin/api/settings",
            json={
                "global_gap": 1.5,
                "global_jitter": 0.2,
                "cooldown_seconds": 30,
                "admin_username": "boss",
                "admin_password": "s3cret-pass",
            },
        )
        assert response.status_code == 200
        state = client.get("/admin/api/state").json()
        assert state["service"]["global_gap"] == 1.5
        assert state["service"]["global_jitter"] == 0.2
        assert state["settings"]["cooldown_seconds"] == 30.0
        assert state["settings"]["admin_username"] == "boss"

    with TestClient(app) as fresh:
        assert fresh.post("/admin/api/login", json={"username": "admin", "password": "admin"}).status_code == 401
        login(fresh, "boss", "s3cret-pass")
        assert fresh.get("/admin/api/state").status_code == 200

    stored = json.loads((tmp_path / "data" / "settings.json").read_text(encoding="utf-8"))
    assert stored["global_gap"] == 1.5 and stored["admin_password"] == "s3cret-pass"


def test_worker_prewarm_scale_restart_and_limits(tmp_path):
    app, created = make_app(tmp_path, workers=1, max_workers=4)
    with TestClient(app) as client:
        login(client)

        started = client.post("/admin/api/workers/prewarm", json={"index": 0}).json()
        assert started["started"] == [0]
        wait_until(lambda: 0 in created and created[0].ready)
        state = client.get("/admin/api/state").json()
        assert state["pool"]["workers"][0]["browser_ready"] is True
        assert state["pool"]["warming"] == []

        scaled = client.post(
            "/admin/api/workers/scale", json={"size": 3, "prewarm": True}
        ).json()
        assert scaled["size"] == 3
        assert sorted(scaled["added"]) == [1, 2]
        assert sorted(scaled["prewarm_started"]) == [1, 2]
        wait_until(lambda: 1 in created and 2 in created and created[1].ready and created[2].ready)
        state = client.get("/admin/api/state").json()
        assert state["pool"]["size"] == 3
        assert all(worker["browser_ready"] for worker in state["pool"]["workers"])
        stored = json.loads((tmp_path / "data" / "settings.json").read_text(encoding="utf-8"))
        assert stored["workers"] == 3

        restarted = client.post(
            "/admin/api/workers/restart", json={"index": 1, "prewarm": True}
        ).json()
        assert restarted["status"] == "ok" and restarted["index"] == 1
        assert restarted["prewarm_started"] == [1]
        wait_until(lambda: created[1].ready and created[1].warm_calls >= 1)
        assert created[1].warm_calls >= 2

        scaled_down = client.post("/admin/api/workers/scale", json={"size": 1}).json()
        assert scaled_down["size"] == 1 and sorted(scaled_down["removed"]) == [1, 2]

        assert client.post("/admin/api/workers/scale", json={"size": 0}).status_code == 400
        assert client.post("/admin/api/workers/scale", json={"size": 99}).status_code == 400
        assert client.post("/admin/api/workers/restart", json={"index": 9}).status_code == 404
        assert client.post("/admin/api/workers/prewarm", json={"index": 9}).status_code == 404

    # A fresh runtime restores the persisted worker count.
    app2, _ = make_app(tmp_path, workers=1, max_workers=4)
    with TestClient(app2) as client2:
        login(client2)
        assert client2.get("/admin/api/state").json()["pool"]["size"] == 1


def test_worker_busy_returns_409(tmp_path):
    app, created = make_app(tmp_path, workers=1)
    gate = threading.Event()
    outcome: dict[str, object] = {}

    with TestClient(app) as client:
        login(client)
        # Create the engine through a warm request, then block its chat().
        client.post("/admin/api/workers/prewarm", json={"index": 0})
        wait_until(lambda: 0 in created and created[0].ready)
        created[0].gate = gate

        def call_chat():
            with TestClient(app) as anon:
                outcome["response"] = anon.post("/v1/chat", json={"message": "slow"})

        thread = threading.Thread(target=call_chat)
        thread.start()
        wait_until(lambda: bool(client.get("/admin/api/state").json()["pool"]["workers"][0]["busy"]))
        assert client.post("/admin/api/workers/scale", json={"size": 1}).status_code == 200
        busy = client.post("/admin/api/workers/restart", json={"index": 0})
        assert busy.status_code == 409
        assert busy.json()["error"]["code"] == "worker_busy"
        gate.set()
        thread.join(timeout=5)
        assert outcome["response"].status_code == 200


def test_threads_overview_clear_and_request_metrics(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "threads-0.json").write_text(
        json.dumps(
            {
                "version": 1,
                "threads": [
                    {"thread_id": "aaaaaaaaaaaaaaaa1", "query": "first", "updated_at": 100},
                    {"thread_id": "bbbbbbbbbbbbbbbb2", "query": "second", "updated_at": 300},
                ],
            }
        ),
        encoding="utf-8",
    )
    (data_dir / "threads-1.json").write_text(
        json.dumps(
            {"version": 1, "threads": [{"thread_id": "cccccccccccccccc3", "query": "third", "updated_at": 200}]}
        ),
        encoding="utf-8",
    )
    app, created = make_app(tmp_path, workers=2)
    with TestClient(app) as client, TestClient(app) as anon:
        login(client)
        state = client.get("/admin/api/state").json()
        assert state["service"]["thread_count"] == 3
        assert [row["id"] for row in state["threads"][:3]] == [
            "bbbbbbbbbbbbbbbb2",
            "cccccccccccccccc3",
            "aaaaaaaaaaaaaaaa1",
        ]
        # API calls are observed; admin polling is not.
        assert anon.get("/v1/models").status_code == 200
        chat = anon.post("/v1/chat", json={"message": "hello"})
        assert chat.status_code == 200 and "worker" in chat.json()["content"]
        state = client.get("/admin/api/state").json()
        assert state["metrics"]["total"] == 2
        paths = [r["path"] for r in state["requests"]]
        assert paths == ["/v1/chat", "/v1/models"]
        assert all(not p.startswith("/admin") for p in paths)
        recorded = state["requests"][0]
        assert recorded["status"] == 200 and recorded["method"] == "POST" and "ms" in recorded

        cleared = client.post("/admin/api/threads/clear", json={})
        assert cleared.status_code == 200
        assert created[0].cleared == 1 and created[1].cleared == 1
        state = client.get("/admin/api/state").json()
        assert state["service"]["thread_count"] == 0 and state["threads"] == []


def test_blocked_error_triggers_global_cooldown(tmp_path):
    app, created = make_app(tmp_path, workers=1)
    with TestClient(app) as client, TestClient(app) as anon:
        login(client)
        first = anon.post("/v1/chat", json={"message": "hello"})
        assert first.status_code == 200
        created[0].mode = "blocked"
        blocked = anon.post("/v1/chat", json={"message": "boom"})
        assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "blocked"
        cooling = anon.post("/v1/chat", json={"message": "again"})
        assert cooling.status_code == 429 and cooling.json()["error"]["code"] == "rate_limit"
        assert "cooldown" in cooling.json()["error"]["message"].lower()
        state = client.get("/admin/api/state").json()
        assert state["service"]["cooldown_remaining"] > 0
        # The blocked attempt and the rejected attempt are both recorded.
        assert state["metrics"]["total"] == 3
