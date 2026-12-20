"""Cookie storage, Set-Cookie merging, proxy selection, and session rotation."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

from curl_cffi import requests

from .models import CookieExpiredError

MIN_COOKIES: set[str] = {"__Secure-1PSID", "__Secure-1PSIDTS"}

RECOMMENDED_COOKIES: set[str] = {
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
    "NID",
    "__Secure-3PSID",
    "__Secure-3PSIDTS",
}

_ROTATE_PAGE_URL = "https://accounts.google.com/RotateCookiesPage"
_ROTATE_API_URL = "https://accounts.google.com/RotateCookies"
_ROTATE_BODY = '[000,"-0000000000000000000"]'
_ROTATE_COOLDOWN_SECONDS = 60.0
_COOKIE_TTL_SECONDS = 30 * 24 * 3600
_MAX_AGE_ZERO_RE = re.compile(r";\s*max-age\s*=\s*0(?:\s*;|\s*$)", re.IGNORECASE)


def default_proxies() -> Optional[dict[str, str]]:
    """Build a curl_cffi proxy dictionary from environment variables."""
    explicit = (os.environ.get("AI_MODE_PROXY") or "").strip()
    if explicit:
        return {"http": explicit, "https": explicit}

    http_proxy = (os.environ.get("HTTP_PROXY") or "").strip() or (
        os.environ.get("http_proxy") or ""
    ).strip()
    https_proxy = (os.environ.get("HTTPS_PROXY") or "").strip() or (
        os.environ.get("https_proxy") or ""
    ).strip()

    if http_proxy or https_proxy:
        return {
            "http": http_proxy or https_proxy,
            "https": https_proxy or http_proxy,
        }
    return None


def _extract_set_cookie_headers(response: Any) -> list[str]:
    """Extract raw Set-Cookie header values from a response object."""
    headers = response.headers
    if hasattr(headers, "get_list"):
        values = headers.get_list("set-cookie")
        if not values:
            values = headers.get_list("Set-Cookie")
        return [v for v in (values or []) if isinstance(v, str)]

    if hasattr(headers, "get"):
        raw = headers.get("set-cookie")
        if raw is None:
            raw = headers.get("Set-Cookie")
        if raw is None and hasattr(headers, "items"):
            collected: list[str] = []
            for key, val in headers.items():
                if isinstance(key, str) and key.lower() == "set-cookie":
                    if isinstance(val, str):
                        collected.append(val)
                    elif isinstance(val, (list, tuple)):
                        collected.extend(item for item in val if isinstance(item, str))
            return collected
        if isinstance(raw, str):
            return [raw]
        if isinstance(raw, (list, tuple)):
            return [item for item in raw if isinstance(item, str)]
    return []


class CookieManager:
    """Manages loading, saving, merging, and rotating Google session cookies."""

    def __init__(self, cookie_file: str | Path, verbose: bool = False) -> None:
        self.cookie_file = Path(cookie_file)
        self.verbose = bool(verbose)
        self._last_rotate: Optional[float] = None

    def _log(self, message: str) -> None:
        if self.verbose:
            print(f"[cookie_manager] {message}", file=sys.stderr)

    def load(self) -> dict[str, str]:
        """Load cookies from JSON file as a flat name -> value mapping."""
        if not self.cookie_file.is_file():
            self._log(
                f"cookie file not found at {self.cookie_file}; continuing in anonymous mode"
            )
            return {}

        raw_text = self.cookie_file.read_text(encoding="utf-8-sig")
        data = json.loads(raw_text)

        cookies: dict[str, str] = {}
        if isinstance(data, dict):
            for name, value in data.items():
                if isinstance(name, str) and isinstance(value, str):
                    cookies[name] = value
        elif isinstance(data, list):
            for entry in data:
                if (
                    isinstance(entry, dict)
                    and "name" in entry
                    and "value" in entry
                    and isinstance(entry["name"], str)
                    and entry["value"] is not None
                ):
                    cookies[entry["name"]] = str(entry["value"])

        if self.verbose:
            missing_required = sorted(k for k in MIN_COOKIES if not cookies.get(k))
            if missing_required:
                self._log(
                    f"missing required cookies: {', '.join(missing_required)}"
                )
            self._log(f"loaded {len(cookies)} cookies from {self.cookie_file}")
            missing_recommended = sorted(
                k for k in RECOMMENDED_COOKIES if not cookies.get(k)
            )
            if missing_recommended:
                self._log(
                    f"missing recommended cookies: {', '.join(missing_recommended)}"
                )

        return cookies

    def save_dict(self, cookies: dict[str, str]) -> None:
        """Persist non-empty, non-expired cookies atomically as a JSON array."""
        expires = int(time.time()) + _COOKIE_TTL_SECONDS
        records = [
            {
                "name": name,
                "value": value,
                "domain": ".google.com",
                "path": "/",
                "expires": expires,
            }
            for name, value in cookies.items()
            if value and value != "EXPIRED"
        ]

        self.cookie_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.cookie_file.with_suffix(self.cookie_file.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(records, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, self.cookie_file)
        self._log(f"saved {len(records)} cookies to {self.cookie_file}")

    def merge_set_cookie(
        self, cookies: dict[str, str], response: Any
    ) -> dict[str, str]:
        """Return a new cookie map updated from Set-Cookie headers on response."""
        updated = dict(cookies)
        changed: list[str] = []

        try:
            raw_headers = _extract_set_cookie_headers(response)
            for header in raw_headers:
                if "=" not in header:
                    continue
                name_part, remainder = header.split("=", 1)
                name = name_part.strip()
                if not name:
                    continue
                value = remainder.split(";", 1)[0].strip()

                should_delete = (
                    not value
                    or value == "EXPIRED"
                    or bool(_MAX_AGE_ZERO_RE.search(header))
                )
                if should_delete:
                    if name in updated:
                        del updated[name]
                        changed.append(f"-{name}")
                elif updated.get(name) != value:
                    updated[name] = value
                    changed.append(name)
        except Exception:
            pass

        if changed:
            self._log(f"merged Set-Cookie changes: {', '.join(changed)}")
        return updated

    def rotate(self, cookies: dict[str, str]) -> dict[str, str]:
        """Rotate Google auth cookies via accounts.google.com/RotateCookies."""
        now = time.time()
        if (
            self._last_rotate is not None
            and (now - self._last_rotate) < _ROTATE_COOLDOWN_SECONDS
        ):
            return cookies

        session = requests.Session(impersonate="chrome131")
        proxies = default_proxies()
        if proxies is not None:
            session.proxies = proxies

        try:
            try:
                session.get(
                    _ROTATE_PAGE_URL,
                    cookies=cookies,
                    headers={"Referer": "https://www.google.com/"},
                    timeout=12,
                )
            except Exception:
                pass

            try:
                response = session.post(
                    _ROTATE_API_URL,
                    cookies=cookies,
                    data=_ROTATE_BODY,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
                        "Origin": "https://accounts.google.com",
                        "Referer": _ROTATE_PAGE_URL,
                    },
                    timeout=15,
                )
            except Exception as exc:
                self._log(f"cookie rotate transport error: {exc}")
                return cookies

            status_code = getattr(response, "status_code", None)
            if status_code == 401:
                raise CookieExpiredError("__Secure-1PSID expired, need re-login")
            if status_code == 429:
                self._log("cookie rotate rate-limited (HTTP 429)")
                return cookies

            try:
                if hasattr(response, "raise_for_status"):
                    response.raise_for_status()
                elif isinstance(status_code, int) and status_code >= 400:
                    raise RuntimeError(f"HTTP {status_code}")
            except Exception as exc:
                self._log(f"cookie rotate error: {exc}")
                return cookies

            self._last_rotate = time.time()
            updated = self.merge_set_cookie(cookies, response)

            if self.verbose:
                old_prefix = cookies.get("__Secure-1PSIDTS", "")[:12]
                new_prefix = updated.get("__Secure-1PSIDTS", "")[:12]
                marker = "==" if old_prefix == new_prefix else "!="
                self._log(
                    f"rotate succeeded: __Secure-1PSIDTS prefix "
                    f"{old_prefix!r} {marker} {new_prefix!r}"
                )

            try:
                self.save_dict(updated)
            except Exception as exc:
                self._log(f"failed to save rotated cookies: {exc}")

            return updated
        finally:
            close_fn = getattr(session, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
