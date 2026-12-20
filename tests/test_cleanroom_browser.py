"""Offline clean-room unit tests for ai_mode_mcp.browser."""

from __future__ import annotations

import io
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import pytest

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from ai_mode_mcp import browser as browser_mod
from ai_mode_mcp.browser import (
    BrowserLaunchError,
    ChromeSession,
    chrome_candidates,
    find_chrome,
    free_port,
)


@pytest.fixture(autouse=True)
def _visible_chrome_for_existing_tests(monkeypatch):
    """Existing launch tests exercise the visible system-Chrome path explicitly."""
    monkeypatch.setenv("AI_MODE_SILENT", "0")


class FakeProcess:
    """Minimal subprocess.Popen substitute for offline tests."""

    def __init__(
        self,
        argv: list[str],
        *,
        returncode: int | None = None,
        wait_timeout: bool = False,
        fail_on_terminate: bool = False,
    ) -> None:
        self.argv = list(argv)
        self._returncode = returncode
        self._wait_timeout = wait_timeout
        self._fail_on_terminate = fail_on_terminate
        self.terminated = False
        self.killed = False
        self.wait_calls: list[float | None] = []

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True
        if self._fail_on_terminate:
            raise OSError("terminate failed")
        if not self._wait_timeout:
            self._returncode = 0

    def kill(self) -> None:
        self.killed = True
        self._returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        if timeout is not None and self._wait_timeout and not self.killed:
            raise subprocess.TimeoutExpired(cmd=self.argv, timeout=timeout)
        if self._returncode is None:
            self._returncode = 0
        return self._returncode


class FakePage:
    """Minimal Playwright Page substitute."""

    def __init__(self, *, fail_close: bool = False) -> None:
        self.default_nav_timeout: int | None = None
        self.goto_calls: list[tuple[str, dict[str, object]]] = []
        self.evaluate_calls: list[tuple[str, object]] = []
        self.html: str = "<html><body>ok</body></html>"
        self.evaluate_result: object = "fetched body"
        self.closed = False
        self._fail_close = fail_close

    def set_default_navigation_timeout(self, timeout_ms: int) -> None:
        self.default_nav_timeout = timeout_ms

    def goto(self, url: str, **kwargs: object) -> None:
        self.goto_calls.append((url, kwargs))

    def content(self) -> str:
        return self.html

    def evaluate(self, expression: str, arg: object = None) -> object:
        self.evaluate_calls.append((expression, arg))
        return self.evaluate_result

    def close(self) -> None:
        self.closed = True
        if self._fail_close:
            raise RuntimeError("page close failed")


class FakeContext:
    """Minimal Playwright BrowserContext substitute."""

    def __init__(
        self,
        pages: list[FakePage] | None = None,
        *,
        fail_close: bool = False,
    ) -> None:
        self.pages: list[FakePage] = list(pages) if pages is not None else []
        self.new_page_count = 0
        self.closed = False
        self._fail_close = fail_close

    def new_page(self) -> FakePage:
        self.new_page_count += 1
        page = FakePage()
        self.pages.append(page)
        return page

    def close(self) -> None:
        self.closed = True
        if self._fail_close:
            raise RuntimeError("context close failed")


class FakeBrowser:
    """Minimal Playwright Browser substitute."""

    def __init__(
        self,
        contexts: list[FakeContext] | None = None,
        *,
        fail_close: bool = False,
    ) -> None:
        self.contexts: list[FakeContext] = (
            list(contexts) if contexts is not None else []
        )
        self.new_context_count = 0
        self.closed = False
        self._fail_close = fail_close

    def new_context(self) -> FakeContext:
        self.new_context_count += 1
        ctx = FakeContext()
        self.contexts.append(ctx)
        return ctx

    def close(self) -> None:
        self.closed = True
        if self._fail_close:
            raise RuntimeError("browser close failed")


class FakeChromium:
    """Minimal Playwright chromium BrowserType substitute."""

    def __init__(
        self,
        browser_factory,
        *,
        connect_error: Exception | None = None,
    ) -> None:
        self._browser_factory = browser_factory
        self._connect_error = connect_error
        self.endpoints: list[str] = []

    def connect_over_cdp(self, *, endpoint_url: str) -> FakeBrowser:
        self.endpoints.append(endpoint_url)
        if self._connect_error is not None:
            raise self._connect_error
        return self._browser_factory()


class FakePlaywright:
    """Minimal started sync Playwright driver substitute."""

    def __init__(self, chromium: FakeChromium, *, fail_stop: bool = False) -> None:
        self.chromium = chromium
        self.stopped = False
        self._fail_stop = fail_stop

    def stop(self) -> None:
        self.stopped = True
        if self._fail_stop:
            raise RuntimeError("playwright stop failed")


class FakePlaywrightStarter:
    """Mimics sync_playwright() returning an object with .start()."""

    def __init__(self, pw_factory) -> None:
        self._pw_factory = pw_factory
        self.started_instances: list[FakePlaywright] = []

    def __call__(self) -> "FakePlaywrightStarter":
        return self

    def start(self) -> FakePlaywright:
        pw = self._pw_factory()
        self.started_instances.append(pw)
        return pw


def _patch_stack(
    monkeypatch: pytest.MonkeyPatch,
    *,
    chrome_bin: str = "/fake/chrome",
    port: int = 43210,
    proc_factory=None,
    urlopen_fn=None,
    browser_factory=None,
    connect_error: Exception | None = None,
    fail_stop: bool = False,
):
    """Patch subprocess, urlopen, playwright, chrome lookup, and port allocation."""
    popen_calls: list[tuple[list[str], dict[str, object]]] = []
    procs: list[FakeProcess] = []
    urlopen_urls: list[str] = []

    monkeypatch.setattr(browser_mod, "find_chrome", lambda path=None: chrome_bin)
    monkeypatch.setattr(browser_mod, "free_port", lambda: port)

    def fake_popen(argv, **kwargs):
        popen_calls.append((list(argv), dict(kwargs)))
        proc = proc_factory(argv) if proc_factory else FakeProcess(argv)
        procs.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    def fake_urlopen(url, timeout=None):
        urlopen_urls.append(url)
        if urlopen_fn is not None:
            return urlopen_fn(url, timeout)
        return io.BytesIO(b'{"Browser": "Chrome/120"}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    browsers: list[FakeBrowser] = []

    def make_browser() -> FakeBrowser:
        b = (
            browser_factory()
            if browser_factory is not None
            else FakeBrowser([FakeContext([FakePage()])])
        )
        browsers.append(b)
        return b

    chromium_instances: list[FakeChromium] = []

    def make_pw() -> FakePlaywright:
        c = FakeChromium(make_browser, connect_error=connect_error)
        chromium_instances.append(c)
        return FakePlaywright(c, fail_stop=fail_stop)

    starter = FakePlaywrightStarter(make_pw)
    monkeypatch.setattr("playwright.sync_api.sync_playwright", starter)

    return {
        "popen_calls": popen_calls,
        "procs": procs,
        "urlopen_urls": urlopen_urls,
        "browsers": browsers,
        "chromium_instances": chromium_instances,
        "starter": starter,
    }


# ---------------------------------------------------------------------------
# Candidate discovery and find_chrome
# ---------------------------------------------------------------------------


def test_chrome_candidates_win32(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PROGRAMFILES", r"C:\PF")
    monkeypatch.setenv("PROGRAMFILES(X86)", r"C:\PF86")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Local")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: {
            "chrome.exe": r"C:\Bin\chrome.exe",
            "chromium.exe": None,
            "msedge.exe": r"C:\Bin\msedge.exe",
        }.get(name),
    )

    cands = chrome_candidates()
    assert os.path.join(r"C:\PF", "Google", "Chrome", "Application", "chrome.exe") in cands
    assert os.path.join(r"C:\PF86", "Google", "Chrome", "Application", "chrome.exe") in cands
    assert os.path.join(r"C:\Local", "Google", "Chrome", "Application", "chrome.exe") in cands
    assert os.path.join(r"C:\Local", "Chromium", "Application", "chrome.exe") in cands
    assert r"C:\Bin\chrome.exe" in cands
    assert r"C:\Bin\msedge.exe" in cands


def test_chrome_candidates_darwin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "/opt/homebrew/bin/chromium" if name == "chromium" else None,
    )

    cands = chrome_candidates()
    assert "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" in cands
    assert (
        os.path.expanduser(
            "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        )
        in cands
    )
    assert "/Applications/Chromium.app/Contents/MacOS/Chromium" in cands
    assert "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge" in cands
    assert "/opt/homebrew/bin/chromium" in cands
    assert all(".exe" not in c.lower() for c in cands)


def test_chrome_candidates_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: {
            "google-chrome": "/usr/bin/google-chrome",
            "chromium-browser": "/usr/bin/chromium-browser",
        }.get(name),
    )

    cands = chrome_candidates()
    assert cands == ["/usr/bin/google-chrome", "/usr/bin/chromium-browser"]
    assert all(".exe" not in c.lower() for c in cands)


def test_find_chrome_priority_with_path_is_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in ("google-chrome", "chromium") else None,
    )
    existing = {"/explicit/chrome", "/env/chrome", "/usr/bin/chromium"}
    monkeypatch.setattr(Path, "is_file", lambda self: str(self) in existing)
    monkeypatch.setenv("AI_MODE_CHROME", "/env/chrome")

    assert find_chrome("/explicit/chrome") == "/explicit/chrome"
    assert find_chrome("/missing/chrome") == "/env/chrome"

    monkeypatch.setenv("AI_MODE_CHROME", "/missing/env")
    assert find_chrome() == "/usr/bin/chromium"

    existing.clear()
    assert find_chrome() is None


def test_find_chrome_honors_os_path_isfile_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("AI_MODE_CHROME", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        os.path,
        "isfile",
        lambda p: p == "/Applications/Chromium.app/Contents/MacOS/Chromium",
    )

    assert find_chrome() == "/Applications/Chromium.app/Contents/MacOS/Chromium"


# ---------------------------------------------------------------------------
# free_port
# ---------------------------------------------------------------------------


def test_free_port_binds_localhost_ephemeral_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, object]] = []

    class DummySocket:
        def __init__(self, family: int, kind: int) -> None:
            events.append(("init", (family, kind)))

        def bind(self, addr: tuple[str, int]) -> None:
            events.append(("bind", addr))

        def getsockname(self) -> tuple[str, int]:
            return ("127.0.0.1", 54321)

        def close(self) -> None:
            events.append(("close", None))

    monkeypatch.setattr(socket, "socket", DummySocket)
    port = free_port()

    assert port == 54321
    assert ("init", (socket.AF_INET, socket.SOCK_STREAM)) in events
    assert ("bind", ("127.0.0.1", 0)) in events
    assert ("close", None) in events


# ---------------------------------------------------------------------------
# ChromeSession argv, launch, CDP connect, and page methods
# ---------------------------------------------------------------------------


def test_session_init_is_lazy_and_origin() -> None:
    session = ChromeSession(host="google.co.jp")
    assert session.origin == "https://google.co.jp"
    assert session.running is False

    with pytest.raises(BrowserLaunchError):
        session.goto("https://google.co.jp")
    with pytest.raises(BrowserLaunchError):
        session.content()
    with pytest.raises(BrowserLaunchError):
        session.evaluate("1 + 1")
    with pytest.raises(BrowserLaunchError):
        session.fetch_text("https://google.co.jp")


def test_start_raises_helpful_error_when_chrome_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser_mod, "find_chrome", lambda path=None: None)
    session = ChromeSession()
    with pytest.raises(BrowserLaunchError) as exc_info:
        session.start()
    msg = str(exc_info.value)
    assert "Chrome" in msg or "Chromium" in msg
    assert "AI_MODE_CHROME" in msg
    assert session.running is False


def test_start_argv_flags_proxy_and_no_headless(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_temp = str(tmp_path / "ai-mode-clean-abc")
    os.makedirs(fake_temp, exist_ok=True)
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix="": fake_temp)

    # Without proxy
    hooks = _patch_stack(monkeypatch, chrome_bin="/bin/chrome", port=9222)
    s1 = ChromeSession()
    s1.start()
    try:
        argv, kwargs = hooks["popen_calls"][0]
        assert argv[0] == "/bin/chrome"
        assert "--remote-debugging-port=9222" in argv
        assert f"--user-data-dir={fake_temp}" in argv
        assert "--no-first-run" in argv
        assert "--no-default-browser-check" in argv
        assert "--window-size=1440,900" in argv
        assert "--no-proxy-server" in argv
        assert not any(arg.startswith("--proxy-server=") for arg in argv)
        assert not any("--headless" in arg for arg in argv)
        assert kwargs.get("stdout") == subprocess.DEVNULL
        assert kwargs.get("stderr") == subprocess.DEVNULL
        assert not kwargs.get("shell")
    finally:
        s1.close()

    # With proxy and explicit port
    hooks2 = _patch_stack(monkeypatch, chrome_bin="/bin/chrome", port=9999)
    profile = tmp_path / "user-profile"
    s2 = ChromeSession(proxy="http://127.0.0.1:8080", profile_dir=profile, port=9333)
    s2.start()
    try:
        argv2, _ = hooks2["popen_calls"][0]
        assert "--remote-debugging-port=9333" in argv2
        assert f"--user-data-dir={profile}" in argv2
        assert "--proxy-server=http://127.0.0.1:8080" in argv2
        assert "--no-proxy-server" not in argv2
        assert not any("--headless" in arg for arg in argv2)
    finally:
        s2.close()


def test_start_connects_reuses_page_and_methods(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    existing_page = FakePage()
    existing_page.html = "<html><body>hello</body></html>"
    existing_page.evaluate_result = '{"ok": true}'

    attempts = {"count": 0}

    def flaky_urlopen(url: str, _timeout: float | None):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise urllib.error.URLError("not ready yet")
        return io.BytesIO(b'{"webSocketDebuggerUrl": "ws://127.0.0.1:43210"}')

    monkeypatch.setattr(time, "sleep", lambda _s: None)
    hooks = _patch_stack(
        monkeypatch,
        port=43210,
        urlopen_fn=flaky_urlopen,
        browser_factory=lambda: FakeBrowser([FakeContext([existing_page])]),
    )

    session = ChromeSession(profile_dir=tmp_path / "prof")
    returned = session.start()
    assert returned is session
    assert session.running is True
    assert hooks["urlopen_urls"] == [
        "http://127.0.0.1:43210/json/version",
        "http://127.0.0.1:43210/json/version",
    ]
    assert hooks["chromium_instances"][0].endpoints == ["http://127.0.0.1:43210"]
    assert existing_page.default_nav_timeout == 45000

    # start() is idempotent when already running
    assert session.start() is session
    assert len(hooks["popen_calls"]) == 1

    # goto / content / evaluate / fetch_text
    session.goto("https://www.google.com/search?q=test", timeout_ms=12345, wait_until="load")
    assert existing_page.goto_calls == [
        ("https://www.google.com/search?q=test", {"timeout": 12345, "wait_until": "load"})
    ]
    assert session.content() == "<html><body>hello</body></html>"
    assert session.evaluate("() => 42", {"k": "v"}) == '{"ok": true}'
    assert existing_page.evaluate_calls[-1] == ("() => 42", {"k": "v"})

    body = session.fetch_text("https://www.google.com/async")
    assert body == '{"ok": true}'
    fetch_expr, fetch_arg = existing_page.evaluate_calls[-1]
    assert "fetch" in fetch_expr
    assert "include" in fetch_expr
    assert fetch_arg == "https://www.google.com/async"

    session.close()
    assert session.running is False


def test_start_creates_context_and_page_when_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    empty_browser = FakeBrowser(contexts=[])
    _patch_stack(
        monkeypatch,
        port=41111,
        browser_factory=lambda: empty_browser,
    )

    session = ChromeSession(profile_dir=tmp_path / "prof2")
    session.start()
    try:
        assert empty_browser.new_context_count == 1
        ctx = empty_browser.contexts[0]
        assert ctx.new_page_count == 1
        assert ctx.pages[0].default_nav_timeout == 45000
        assert session.running is True
    finally:
        session.close()


def test_start_creates_page_when_context_has_no_pages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    empty_ctx = FakeContext(pages=[])
    _patch_stack(
        monkeypatch,
        port=41112,
        browser_factory=lambda: FakeBrowser([empty_ctx]),
    )

    session = ChromeSession(profile_dir=tmp_path / "prof3")
    session.start()
    try:
        assert empty_ctx.new_page_count == 1
        assert empty_ctx.pages[0].default_nav_timeout == 45000
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Failure handling & cleanup
# ---------------------------------------------------------------------------


def test_early_process_exit_raises_and_cleans_owned_temp_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    owned_dir = tmp_path / "ai-mode-clean-early"
    owned_dir.mkdir()
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix="": str(owned_dir))

    _patch_stack(
        monkeypatch,
        proc_factory=lambda argv: FakeProcess(argv, returncode=1),
    )

    session = ChromeSession()
    with pytest.raises(BrowserLaunchError, match="exited"):
        session.start()

    assert session.running is False
    assert not owned_dir.exists()


def test_cdp_timeout_raises_terminates_process_and_cleans_temp_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    owned_dir = tmp_path / "ai-mode-clean-timeout"
    owned_dir.mkdir()
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix="": str(owned_dir))

    fake_clock = {"t": 0.0}

    def fake_monotonic() -> float:
        return fake_clock["t"]

    def fake_sleep(dt: float) -> None:
        fake_clock["t"] += dt

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)

    def always_fail(_url: str, _timeout: float | None):
        raise urllib.error.URLError("connection refused")

    hooks = _patch_stack(monkeypatch, urlopen_fn=always_fail)

    session = ChromeSession(startup_timeout=0.5)
    with pytest.raises(BrowserLaunchError, match="Timed out"):
        session.start()

    assert session.running is False
    assert hooks["procs"][0].terminated is True
    assert not owned_dir.exists()


def test_cdp_connect_failure_cleans_up_playwright_process_and_temp_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    owned_dir = tmp_path / "ai-mode-clean-cdpfail"
    owned_dir.mkdir()
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix="": str(owned_dir))

    hooks = _patch_stack(
        monkeypatch,
        connect_error=RuntimeError("cdp handshake failed"),
    )

    session = ChromeSession()
    with pytest.raises(BrowserLaunchError, match="cdp handshake failed"):
        session.start()

    assert session.running is False
    assert hooks["starter"].started_instances[0].stopped is True
    assert hooks["procs"][0].terminated is True
    assert not owned_dir.exists()


# ---------------------------------------------------------------------------
# close(), idempotency, ownership, restart, and context manager
# ---------------------------------------------------------------------------


def test_close_owned_temp_dir_removed_caller_profile_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    owned_dir = tmp_path / "ai-mode-clean-owned"
    owned_dir.mkdir()
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix="": str(owned_dir))

    hooks = _patch_stack(monkeypatch)
    s_owned = ChromeSession()
    s_owned.start()
    s_owned.close()
    assert not owned_dir.exists()
    assert hooks["procs"][0].terminated is True

    # Caller-supplied profile_dir (with non-existent nested parent) is created and preserved
    caller_dir = tmp_path / "nested" / "caller-profile"
    assert not caller_dir.exists()
    s_caller = ChromeSession(profile_dir=caller_dir)
    s_caller.start()
    assert caller_dir.is_dir()
    s_caller.close()
    assert caller_dir.is_dir()


def test_close_kills_unresponsive_process_and_is_idempotent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    failing_page = FakePage(fail_close=True)
    failing_ctx = FakeContext([failing_page], fail_close=True)
    failing_browser = FakeBrowser([failing_ctx], fail_close=True)

    hooks = _patch_stack(
        monkeypatch,
        proc_factory=lambda argv: FakeProcess(argv, wait_timeout=True),
        browser_factory=lambda: failing_browser,
        fail_stop=True,
    )

    session = ChromeSession(profile_dir=tmp_path / "prof-kill")
    session.start()
    proc = hooks["procs"][0]
    pw = hooks["starter"].started_instances[0]

    # close() must not raise even when every handle's close/stop raises
    session.close()
    assert failing_page.closed is True
    assert failing_ctx.closed is True
    assert failing_browser.closed is True
    assert pw.stopped is True
    assert proc.terminated is True
    assert proc.killed is True
    assert proc.wait_calls == [5, None]
    assert session.running is False

    # Idempotent second close does nothing and does not re-terminate
    proc.terminated = False
    proc.killed = False
    session.close()
    assert proc.terminated is False
    assert proc.killed is False


def test_close_does_not_terminate_already_exited_process_and_allows_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hooks = _patch_stack(monkeypatch)
    session = ChromeSession(profile_dir=tmp_path / "prof-restart")
    session.start()
    first_proc = hooks["procs"][0]

    # Simulate external process exit
    first_proc._returncode = 0
    assert session.running is False

    session.close()
    assert first_proc.terminated is False
    assert first_proc.killed is False

    # Re-starting works cleanly and launches a new process
    session.start()
    assert session.running is True
    assert len(hooks["procs"]) == 2
    assert hooks["procs"][1] is not first_proc
    session.close()
    assert hooks["procs"][1].terminated is True


def test_context_manager_starts_and_closes_on_exit_and_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hooks = _patch_stack(monkeypatch)

    with ChromeSession(profile_dir=tmp_path / "cm1") as session:
        assert session.running is True
    assert session.running is False
    assert hooks["procs"][0].terminated is True

    with pytest.raises(ValueError, match="boom"):
        with ChromeSession(profile_dir=tmp_path / "cm2") as session2:
            assert session2.running is True
            raise ValueError("boom")
    assert session2.running is False
    assert hooks["procs"][1].terminated is True


def test_silent_chrome_helpers_are_darwin_only(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert browser_mod._find_silent_chrome() is None
    with pytest.raises(RuntimeError):
        browser_mod._ensure_silent_helper()


def test_macos_silent_launch_uses_chrome_for_testing_and_injects_helper(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("AI_MODE_SILENT", "1")
    monkeypatch.delenv("AI_MODE_SILENT_CHROME", raising=False)
    hooks = _patch_stack(monkeypatch, chrome_bin="/should/not/be/used", port=9555)
    monkeypatch.setattr(browser_mod, "_find_silent_chrome", lambda: "/fake/Chrome for Testing")
    helper = tmp_path / "libSilentChrome.dylib"
    helper.write_bytes(b"fake-dylib")
    monkeypatch.setattr(browser_mod, "_ensure_silent_helper", lambda: helper)

    session = ChromeSession(profile_dir=tmp_path / "silent-profile")
    assert session._silent is True
    session.start()
    try:
        argv, kwargs = hooks["popen_calls"][0]
        assert argv[0] == "/fake/Chrome for Testing"
        for flag in browser_mod._SILENT_CHROME_FLAGS:
            assert flag in argv
        assert not any("--headless" in arg for arg in argv)
        assert kwargs["env"]["DYLD_INSERT_LIBRARIES"] == str(helper)
    finally:
        session.close()


def test_explicit_chrome_path_disables_default_silent_mode(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("AI_MODE_SILENT", "1")
    session = ChromeSession(chrome_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    assert session._silent is False
