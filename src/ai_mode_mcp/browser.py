"""Chrome CDP session controller for ai_mode_mcp."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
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


# Extra flags for headful-but-invisible Chrome for Testing on macOS.
_SILENT_CHROME_FLAGS = (
    "--use-mock-keychain",
    "--password-store=basic",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=MacWebContentsOcclusion",
)

_SILENT_BUILD_LOCK = threading.Lock()

_TRUTHY_ENV = {"1", "true", "yes", "on"}
_FALSY_ENV = {"0", "false", "no", "off"}


def _find_silent_chrome() -> str | None:
    """Locate an ad-hoc-signed Chrome for Testing that accepts the silent helper."""
    if sys.platform != "darwin":
        return None
    override = (os.getenv("AI_MODE_SILENT_CHROME") or "").strip()
    if override and Path(override).is_file():
        return override

    candidates: list[Path] = []
    cache = Path.home() / "Library" / "Caches" / "ms-playwright"
    if cache.is_dir():
        candidates.extend(
            cache.glob(
                "chromium-*/chrome-mac*/Google Chrome for Testing.app/"
                "Contents/MacOS/Google Chrome for Testing"
            )
        )
    candidates.extend(
        [
            Path(
                "/Applications/Google Chrome for Testing.app/"
                "Contents/MacOS/Google Chrome for Testing"
            ),
            Path.home()
            / "Applications/Google Chrome for Testing.app/"
            "Contents/MacOS/Google Chrome for Testing",
        ]
    )
    existing = [p for p in candidates if p.is_file()]
    if not existing:
        return None
    existing.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return str(existing[0])


def _ensure_silent_helper() -> Path:
    """Compile the macOS silent helper (Objective-C) into a cached dylib."""
    if sys.platform != "darwin":
        raise RuntimeError("macOS silent helper is only available on macOS")
    candidates = [
        Path(__file__).resolve().parent / "silent_chrome.m",
        Path(__file__).resolve().parents[2] / "scripts" / "silent_chrome.m",
    ]
    source = next((p for p in candidates if p.is_file()), None)
    if source is None:
        raise RuntimeError(f"silent Chrome helper source not found: {candidates[0]}")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()[:12]
    cache_dir = Path.home() / "Library" / "Caches" / "ai-mode-mcp"
    target = cache_dir / f"libSilentChrome-{digest}-{platform.machine()}.dylib"
    if target.is_file() and target.stat().st_size > 0:
        return target

    clang = shutil.which("clang") or (
        "/usr/bin/clang" if Path("/usr/bin/clang").is_file() else None
    )
    if not clang:
        raise RuntimeError(
            "macOS silent mode needs Xcode Command Line Tools (clang). "
            "Install them with: xcode-select --install"
        )
    with _SILENT_BUILD_LOCK:
        if target.is_file() and target.stat().st_size > 0:
            return target
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_dir / f".{target.name}.{os.getpid()}.tmp"
        try:
            result = subprocess.run(
                [
                    clang,
                    "-dynamiclib",
                    "-framework",
                    "Cocoa",
                    "-O2",
                    "-o",
                    str(tmp),
                    str(source),
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if result.returncode != 0 or not tmp.is_file():
                detail = (result.stderr or result.stdout or "").strip()[-500:]
                raise RuntimeError(
                    "failed to build macOS silent Chrome helper "
                    f"(clang rc={result.returncode}): {detail}"
                )
            tmp.replace(target)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
    return target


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
        silent: bool | None = None,
    ) -> None:
        self.host = host
        self.proxy = proxy
        self.profile_dir = profile_dir
        self.chrome_path = chrome_path
        self.verbose = verbose
        self.startup_timeout = startup_timeout
        self.port = port
        if silent is None:
            disabled = (os.getenv("AI_MODE_SILENT") or "1").strip().lower() in _FALSY_ENV
            # Silent by default on macOS unless the caller pinned an explicit Chrome
            # path or asked for a visible browser with AI_MODE_SILENT=0.
            silent = sys.platform == "darwin" and not chrome_path and not disabled
        self._silent = bool(silent and sys.platform == "darwin")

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

        if self._silent:
            executable = _find_silent_chrome()
            if not executable:
                raise BrowserLaunchError(
                    "macOS silent mode needs Playwright Chrome for Testing. "
                    "Run: python -m playwright install chromium "
                    "(or set AI_MODE_SILENT=0 to use a visible system Chrome)."
                )
        else:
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
            popen_env: dict[str, str] | None = None
            if self._silent:
                argv.extend(_SILENT_CHROME_FLAGS)
                helper = _ensure_silent_helper()
                popen_env = os.environ.copy()
                popen_env["DYLD_INSERT_LIBRARIES"] = str(helper)
                self._log(
                    f"macOS silent mode: Chrome for Testing ({executable}), Dock/window hidden"
                )
            self._log(f"Launching browser on port {port}: {executable}")

            self._proc = subprocess.Popen(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=popen_env,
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
