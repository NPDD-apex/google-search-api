"""JSON-file persistence for the AI Mode gateway (API keys, usage, request log, settings)."""
from __future__ import annotations

import hmac
import json
import secrets
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any


def _now() -> float:
    return time.time()


class GatewayStore:
    """Small persistent store under data/ shared by the admin console and the API."""

    def __init__(self, data_dir: str | Path = "data", max_log_lines: int = 2000):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._keys_path = self.dir / "api_keys.json"
        self._settings_path = self.dir / "settings.json"
        self._log_path = self.dir / "requests.jsonl"
        self._max_log_lines = max_log_lines
        self._lock = threading.Lock()
        self.keys: list[dict[str, Any]] = self._load_keys()
        self.settings: dict[str, Any] = self._load_settings()
        self.recent: deque[dict[str, Any]] = deque(maxlen=max_log_lines)
        self._load_log()

    # ── keys ────────────────────────────────────────────────────────

    def _load_keys(self) -> list[dict[str, Any]]:
        try:
            if self._keys_path.is_file():
                data = json.loads(self._keys_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return list(data.get("keys") or [])
                if isinstance(data, list):
                    return data
        except Exception:
            pass
        return []

    def _save_keys(self) -> None:
        try:
            self._keys_path.write_text(
                json.dumps({"keys": self.keys}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def list_keys(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(k) for k in self.keys]

    def find_key(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            for k in self.keys:
                if hmac.compare_digest(str(k.get("key", "")), str(key or "")):
                    return dict(k)
        return None

    def ensure_key(self, key: str, name: str = "default") -> dict[str, Any]:
        with self._lock:
            for k in self.keys:
                if k.get("key") == key:
                    return dict(k)
            entry = {
                "id": uuid.uuid4().hex[:12],
                "name": name,
                "key": key,
                "enabled": True,
                "created_at": _now(),
                "last_used": 0.0,
                "requests": 0,
                "errors": 0,
            }
            self.keys.append(entry)
            self._save_keys()
            return dict(entry)

    def add_key(self, name: str = "", key: str | None = None) -> dict[str, Any]:
        with self._lock:
            name = (name or "").strip() or f"key-{len(self.keys) + 1}"
            if not key:
                key = "sk-aimode-" + secrets.token_hex(16)
            entry = {
                "id": uuid.uuid4().hex[:12],
                "name": name,
                "key": key,
                "enabled": True,
                "created_at": _now(),
                "last_used": 0.0,
                "requests": 0,
                "errors": 0,
            }
            self.keys.append(entry)
            self._save_keys()
            return dict(entry)

    def remove_key(self, key_id: str) -> bool:
        with self._lock:
            before = len(self.keys)
            self.keys = [k for k in self.keys if k.get("id") != key_id]
            if len(self.keys) == before:
                return False
            self._save_keys()
            return True

    def update_key(self, key_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            for k in self.keys:
                if k.get("id") == key_id:
                    for f in ("name", "enabled"):
                        if f in fields:
                            k[f] = fields[f]
                    self._save_keys()
                    return dict(k)
        return None

    def record_usage(self, key: str | None, ok: bool) -> None:
        if not key:
            return
        with self._lock:
            for k in self.keys:
                if k.get("key") == key:
                    k["last_used"] = _now()
                    k["requests"] = int(k.get("requests") or 0) + 1
                    if not ok:
                        k["errors"] = int(k.get("errors") or 0) + 1
                    self._save_keys()
                    return

    def key_name(self, key: str | None) -> str:
        if not key:
            return ""
        with self._lock:
            for k in self.keys:
                if hmac.compare_digest(str(k.get("key", "")), str(key)):
                    return str(k.get("name") or "")
        return ""

    # ── request log ─────────────────────────────────────────────────

    def _load_log(self) -> None:
        try:
            if self._log_path.is_file():
                lines = self._log_path.read_text(encoding="utf-8").splitlines()[
                    -self._max_log_lines :
                ]
                for line in lines:
                    try:
                        self.recent.append(json.loads(line))
                    except Exception:
                        pass
        except Exception:
            pass

    def record_request(self, record: dict[str, Any]) -> None:
        with self._lock:
            self.recent.append(record)
            try:
                with self._log_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            except Exception:
                pass

    def trim_log(self) -> None:
        """Keep the jsonl file bounded (call on startup)."""
        try:
            if not self._log_path.is_file():
                return
            lines = self._log_path.read_text(encoding="utf-8").splitlines()
            if len(lines) > self._max_log_lines:
                self._log_path.write_text(
                    "\n".join(lines[-self._max_log_lines :]) + "\n", encoding="utf-8"
                )
        except Exception:
            pass

    def recent_requests(self, n: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self.recent)
        return items[-n:][::-1]

    # ── settings ────────────────────────────────────────────────────

    def _load_settings(self) -> dict[str, Any]:
        try:
            if self._settings_path.is_file():
                data = json.loads(self._settings_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def _save_settings(self) -> None:
        try:
            self._settings_path.write_text(
                json.dumps(self.settings, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.settings)

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.settings.update(patch)
            self._save_settings()
            return dict(self.settings)
