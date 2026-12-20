"""Admin session auth for the gateway console (cookie based, in-memory sessions)."""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from typing import Any, Callable


class AdminAuth:
    def __init__(self, store, config_getter: Callable[[], dict[str, Any]], ttl: int = 12 * 3600):
        self._store = store
        self._cfg = config_getter
        self._ttl = int(ttl)
        self._sessions: dict[str, float] = {}
        self._lock = threading.Lock()

    def creds(self) -> tuple[str, str]:
        s = self._store.get_settings()
        cfg_admin = self._cfg().get("admin") or {}
        username = str(s.get("admin_username") or cfg_admin.get("username") or "admin")
        password = str(s.get("admin_password") or cfg_admin.get("password") or "admin")
        return username, password

    def login(self, username: str, password: str) -> str | None:
        u, p = self.creds()
        if hmac.compare_digest(str(username or ""), u) and hmac.compare_digest(
            str(password or ""), p
        ):
            token = secrets.token_urlsafe(32)
            with self._lock:
                self._prune()
                self._sessions[token] = time.time() + self._ttl
            return token
        return None

    def check(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            exp = self._sessions.get(token)
            if not exp:
                return False
            if exp < time.time():
                self._sessions.pop(token, None)
                return False
            return True

    def logout(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._sessions.pop(token, None)

    def set_password(self, new_password: str) -> None:
        self._store.update_settings({"admin_password": str(new_password)})

    def _prune(self) -> None:
        now = time.time()
        dead = [t for t, exp in self._sessions.items() if exp < now]
        for t in dead:
            self._sessions.pop(t, None)
