"""Configuration loader with priority: environment > config file > built-in defaults."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

CONFIG_FILENAMES: tuple[str, ...] = (
    "ai-mode.config.json",
    "config.json",
    ".ai-mode.json",
)

_DEFAULTS: dict[str, Any] = {
    "cookie_file": "cookies.json",
    "proxy": None,
    "host": "www.google.com",
    "thread_store": None,
    "verbose": False,
    "hl": None,
    "bind_host": "127.0.0.1",
    "port": 8080,
    "workers": 1,
    "api_keys": [],
}

_ENV_MAP: tuple[tuple[str, str], ...] = (
    ("AI_MODE_COOKIE_FILE", "cookie_file"),
    ("AI_MODE_PROXY", "proxy"),
    ("AI_MODE_HOST", "host"),
    ("AI_MODE_THREAD_STORE", "thread_store"),
    ("AI_MODE_VERBOSE", "verbose"),
    ("AI_MODE_HL", "hl"),
    ("HOST", "bind_host"),
    ("PORT", "port"),
    ("AI_MODE_WORKERS", "workers"),
    ("AI_MODE_API_KEYS", "api_keys"),
)

_BIND_ALIASES: tuple[str, ...] = ("listen", "bind")
_TRUTHY_STRINGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_MAX_ROOT_WALK = 8


def _coerce_value(key: str, value: Any) -> Any:
    """Coerce a raw configuration value according to key-specific rules."""
    if value is None:
        return None

    if key == "port":
        if isinstance(value, bool):
            return 8080
        try:
            return int(value)
        except (TypeError, ValueError):
            return 8080

    if key == "workers":
        if isinstance(value, bool):
            return 1
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return 1

    if key == "api_keys":
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        if isinstance(value, (list, tuple)):
            return [
                str(item).strip()
                for item in value
                if item is not None and str(item).strip()
            ]
        return []

    if key == "verbose":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in _TRUTHY_STRINGS

    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _is_project_root(directory: Path) -> bool:
    """Return True if directory contains a recognized project marker."""
    if any((directory / name).is_file() for name in CONFIG_FILENAMES):
        return True
    if (directory / "cookies.json").is_file():
        return True
    if (
        (directory / "pyproject.toml").is_file()
        and (directory / "src" / "ai_mode_mcp").is_dir()
    ):
        return True
    return False


def find_project_root(start: str | Path | None = None) -> Optional[Path]:
    """Walk up at most 8 directories from start (or cwd) to locate a project root."""
    base = Path(start) if start is not None else Path.cwd()
    base = base.expanduser().resolve()
    if base.is_file():
        base = base.parent

    current = base
    for _ in range(_MAX_ROOT_WALK):
        if _is_project_root(current):
            return current
        parent = current.parent
        if parent == current:
            break
        current = parent
    return None


def _resolve_config_file(
    path: str | Path | None, cwd: Path, cwd_root: Optional[Path]
) -> Optional[Path]:
    """Locate the active config file according to precedence rules."""
    if path is not None and str(path).strip():
        candidate = Path(path).expanduser()
        if candidate.is_file():
            return candidate.resolve()

    env_path = (os.environ.get("AI_MODE_CONFIG") or "").strip()
    if env_path:
        candidate = Path(env_path).expanduser()
        if candidate.is_file():
            return candidate.resolve()

    for filename in CONFIG_FILENAMES:
        candidate = cwd / filename
        if candidate.is_file():
            return candidate.resolve()

    if cwd_root is not None:
        for filename in CONFIG_FILENAMES:
            candidate = cwd_root / filename
            if candidate.is_file():
                return candidate.resolve()

    return None


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load merged settings with precedence: environment > config file > defaults."""
    cfg: dict[str, Any] = {
        key: (list(val) if isinstance(val, list) else val)
        for key, val in _DEFAULTS.items()
    }

    cwd = Path.cwd().resolve()
    cwd_root = find_project_root(cwd)
    config_file = _resolve_config_file(path, cwd, cwd_root)

    if config_file is not None:
        try:
            raw_text = config_file.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw_text)
        except Exception as exc:
            cfg["_config_error"] = str(exc)
        else:
            if isinstance(parsed, dict):
                for alias in _BIND_ALIASES:
                    if alias in parsed:
                        coerced = _coerce_value("bind_host", parsed[alias])
                        if coerced is not None and coerced != "":
                            cfg["bind_host"] = coerced
                for key in _DEFAULTS:
                    if key in parsed:
                        coerced = _coerce_value(key, parsed[key])
                        if coerced is not None and coerced != "":
                            cfg[key] = coerced
            cfg["_config_path"] = str(config_file)

    for env_name, cfg_key in _ENV_MAP:
        raw_env = os.environ.get(env_name)
        if raw_env is not None and raw_env.strip():
            cfg[cfg_key] = _coerce_value(cfg_key, raw_env)

    base_dir: Optional[Path] = config_file.parent if config_file is not None else cwd_root
    if base_dir is not None:
        cfg["_project_root"] = str(base_dir)
        for path_key in ("cookie_file", "thread_store"):
            value = cfg.get(path_key)
            if isinstance(value, str) and value:
                target = Path(value).expanduser()
                if not target.is_absolute():
                    cfg[path_key] = str((base_dir / target).resolve())

    return cfg
