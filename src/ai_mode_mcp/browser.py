"""Chrome CDP session controller for ai_mode_mcp."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.request

from .models import AIError

_ORIG_PATH_IS_FILE = Path.is_file
_ORIG_OS_PATH_ISFILE = os.path.isfile

_DEFAULT_NAV_TIMEOUT_MS = 45000
_CDP_POLL_INTERVAL_S = 0.25
_CDP_REQUEST_TIMEOUT_S = 1.0
_FETCH_TEXT_JS = (
    'async (u) => { const r = await fetch(u, {credentials: "include"}); '
    "return await r.text(); }"
)


class BrowserLaunchError(AIError, RuntimeError):
    """Raised when launching or connecting to Chrome/Chromium fails."""


def _is_existing_file(path: str) -> bool:
    """Check whether *path* refers to an existing file, honoring monkeypatches."""
    if os.path.isfile is not _ORIG_OS_PATH_ISFILE:
        return bool(os.path.isfile(path))
    if Path.is_file is not _ORIG_PATH_IS_FILE:
        return bool(Path(path).is_file())
    return Path(path).is_file()


def chrome_candidates() -> list[str]:
    """Return platform-appropriate candidate paths for Chrome/Chromium binaries."""
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(path: str | None) -> None:
        if path and path not in seen:
            seen.add(path)
            candidates.append(path)

    if sys.platform == "win32":
        program_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        program_files_x86 = os.environ.get(
            "PROGRAMFILES(X86)", r"C:\Program Files (x86)"
        )
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data is None:
            local_app_data = os.path.join(os.path.expanduser("~"), "AppData", "Local")

        for root in (program_files, program_files_x86, local_app_data):
            if root:
                _add(
                    os.path.join(
                        root, "Google", "Chrome", "Application", "chrome.exe"
                    )
                )
        if local_app_data:
            _add(
                os.path.join(
                    local_app_data, "Chromium", "Application", "chrome.exe"
                )
            )
        for binary in ("chrome.exe", "chromium.exe", "msedge.exe"):
            _add(shutil.which(binary))
    elif sys.platform == "darwin":
        for path in (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            os.path.expanduser(
                "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
            ),
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ):
            _add(path)
        for binary in ("google-chrome", "chromium"):
            _add(shutil.which(binary))
    else:
        for binary in (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
        ):
            _add(shutil.which(binary))

    return candidates


def find_chrome(chrome_path: str | None = None) -> str | None:
    """Locate an existing Chrome/Chromium executable, or return None."""
    if chrome_path:
        expanded = os.path.expanduser(str(chrome_path))
        if _is_existing_file(expanded):
            return expanded

    env_chrome = os.environ.get("AI_MODE_CHROME")
    if env_chrome:
        expanded = os.path.expanduser(env_chrome)
        if _is_existing_file(expanded):
            return expanded

    for candidate in chrome_candidates():
        if _is_existing_file(candidate):
            return candidate

    return None


def free_port() -> int:
    """Find and return an available local IPv4 TCP port."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


class ChromeSession:
    """Manages a headed Chrome/Chromium process connected via Playwright CDP."""

    def __init__(
        self,
        *,
        host: str = "www.google.com",
        proxy: str | None = None,
        profile_dir: str | Path | None = None,
        chrome_path: str | None = None,
        verbose: bool = False,
        startup_timeout: float = 20.0,
        port: int | None = None,
    ) -> None:
        self.host = host
        self.proxy = proxy
        self.profile_dir = profile_dir
        self.chrome_path = chrome_path
        self.verbose = verbose
        self.startup_timeout = startup_timeout
        self.port = port

        self._proc: subprocess.Popen[Any] | None = None
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._active_profile_dir: str | None = None
        self._owned_profile_dir: str | None = None
        self._active_port: int | None = None

    @property
    def origin(self) -> str:
        """Return the HTTPS origin for the configured host."""
        return f"https://{self.host}"

    @property
    def running(self) -> bool:
        """Return True iff the browser session is started and the process is alive."""
        return (
            self._proc is not None
            and self._page is not None
            and self._proc.poll() is None
        )

    def _log(self, message: str) -> None:
        if self.verbose:
            sys.stderr.write(f"[ChromeSession] {message}\n")

    def _wait_for_cdp(self, port: int) -> None:
        version_url = f"http://127.0.0.1:{port}/json/version"
        deadline = time.monotonic() + max(0.0, float(self.startup_timeout))

        while True:
            if self._proc is None:
                raise BrowserLaunchError("Chrome process is not running.")
            exit_code = self._proc.poll()
            if exit_code is not None:
                raise BrowserLaunchError(
                    f"Chrome exited early during startup with code {exit_code}."
                )

            try:
                resp = urllib.request.urlopen(
                    version_url, timeout=_CDP_REQUEST_TIMEOUT_S
                )
                try:
                    status = getattr(resp, "status", None)
                    if hasattr(resp, "read"):
                        resp.read()
                finally:
                    if hasattr(resp, "close"):
                        resp.close()
                if not (isinstance(status, int) and status >= 400):
                    return
            except Exception:
                pass

            exit_code = self._proc.poll()
            if exit_code is not None:
                raise BrowserLaunchError(
                    f"Chrome exited early during startup with code {exit_code}."
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BrowserLaunchError(
                    f"Timed out after {self.startup_timeout}s waiting for Chrome CDP "
                    f"endpoint at {version_url}."
                )
            time.sleep(min(_CDP_POLL_INTERVAL_S, remaining))

    def start(self) -> "ChromeSession":
        """Launch Chrome with remote debugging and connect Playwright over CDP."""
        if self.running:
            return self

        # Clean up any stale handles if a previous process exited unexpectedly.
        if (
            self._proc is not None
            or self._playwright is not None
            or self._owned_profile_dir is not None
        ):
            self.close()

        executable = find_chrome(self.chrome_path)
        if not executable:
            raise BrowserLaunchError(
                "Could not find Chrome or Chromium executable. "
                "Please install Chrome/Chromium or set the AI_MODE_CHROME "
                "environment variable."
            )

        if self.profile_dir is not None:
            profile_path = Path(self.profile_dir).expanduser()
            profile_path.mkdir(parents=True, exist_ok=True)
            self._active_profile_dir = str(profile_path)
            self._owned_profile_dir = None
        else:
            temp_dir = tempfile.mkdtemp(prefix="ai-mode-clean-")
            self._active_profile_dir = temp_dir
            self._owned_profile_dir = temp_dir

        try:
            port = self.port if self.port is not None else free_port()
            self._active_port = port

            argv = [
                executable,
                f"--remote-debugging-port={port}",
                f"--user-data-dir={self._active_profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-size=1440,900",
                f"--proxy-server={self.proxy}" if self.proxy else "--no-proxy-server",
            ]
            self._log(f"Launching browser on port {port}: {executable}")

            self._proc = subprocess.Popen(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            self._wait_for_cdp(port)

            import playwright.sync_api

            pw = playwright.sync_api.sync_playwright().start()
            self._playwright = pw

            endpoint_url = f"http://127.0.0.1:{port}"
            browser = pw.chromium.connect_over_cdp(endpoint_url=endpoint_url)
            self._browser = browser

            contexts = getattr(browser, "contexts", None) or []
            if contexts:
                context = contexts[0]
            elif hasattr(browser, "new_context"):
                context = browser.new_context()
            else:
                raise BrowserLaunchError(
                    "Connected Chrome browser exposed no browser context."
                )
            self._context = context

            pages = getattr(context, "pages", None) or []
            if pages:
                page = pages[0]
            else:
                page = context.new_page()
            self._page = page

            if hasattr(page, "set_default_navigation_timeout"):
                page.set_default_navigation_timeout(_DEFAULT_NAV_TIMEOUT_MS)
            elif hasattr(page, "set_default_timeout"):
                page.set_default_timeout(_DEFAULT_NAV_TIMEOUT_MS)

            self._log(f"Connected over CDP at {endpoint_url}")
            return self
        except BrowserLaunchError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise BrowserLaunchError(
                f"Failed to start Chrome CDP session: {exc}"
            ) from exc

    def close(self) -> None:
        """Close Playwright handles, terminate the owned Chrome process, and clean up."""
        page = self._page
        context = self._context
        browser = self._browser
        pw = self._playwright
        proc = self._proc
        owned_dir = self._owned_profile_dir

        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._proc = None
        self._owned_profile_dir = None
        self._active_profile_dir = None
        self._active_port = None

        if page is not None:
            try:
                page.close()
            except Exception:
                pass

        if context is not None:
            try:
                context.close()
            except Exception:
                pass

        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass

        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass

        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except (subprocess.TimeoutExpired, TimeoutError):
                        proc.kill()
                        try:
                            proc.wait()
                        except Exception:
                            pass
            except Exception:
                pass

        if owned_dir is not None:
            try:
                shutil.rmtree(owned_dir, ignore_errors=True)
            except Exception:
                pass

    def __enter__(self) -> "ChromeSession":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _require_page(self) -> Any:
        if not self.running or self._page is None:
            raise BrowserLaunchError(
                "ChromeSession is not running; call start() before using the page."
            )
        return self._page

    def goto(
        self,
        url: str,
        *,
        timeout_ms: int = _DEFAULT_NAV_TIMEOUT_MS,
        wait_until: str = "domcontentloaded",
    ) -> None:
        """Navigate the active page to *url*."""
        page = self._require_page()
        page.goto(url, timeout=timeout_ms, wait_until=wait_until)

    def content(self) -> str:
        """Return the current page HTML content."""
        page = self._require_page()
        return str(page.content())

    def evaluate(self, expression: str, arg: object = None) -> object:
        """Evaluate a JavaScript expression in the active page."""
        page = self._require_page()
        return page.evaluate(expression, arg)

    def fetch_text(self, url: str) -> str:
        """Perform an in-page fetch() with credentials included and return body text."""
        result = self.evaluate(_FETCH_TEXT_JS, url)
        return "" if result is None else str(result)


__all__ = [
    "BrowserLaunchError",
    "ChromeSession",
    "chrome_candidates",
    "find_chrome",
    "free_port",
]
