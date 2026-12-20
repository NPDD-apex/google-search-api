"""Offline unit tests for clean-room ai_mode_mcp.engine."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from ai_mode_mcp.browser import BrowserLaunchError
from ai_mode_mcp.engine import (
    AIEngine,
    BlockedError,
    BootstrapError,
    SoftBlockedError,
    build_search_url,
    extract_attr,
    resolve_host,
)
from ai_mode_mcp.models import ChatMessage, IncompleteAnswerError


@pytest.fixture(autouse=True)
def _skip_homepage_warmup_delay(monkeypatch):
    monkeypatch.setattr("ai_mode_mcp.engine.time.sleep", lambda *_args, **_kwargs: None)


class FakeSession:
    """In-memory stand-in for ChromeSession that records calls without I/O."""

    def __init__(
        self,
        *,
        host: str = "www.google.com",
        proxy: str | None = None,
        profile_dir: str | Path | None = None,
        verbose: bool = False,
        pages: list[str] | None = None,
        fragments: list[str] | None = None,
        start_error: Exception | None = None,
    ) -> None:
        self.host = host
        self.proxy = proxy
        self.profile_dir = profile_dir
        self.verbose = verbose
        self._pages = list(pages or [])
        self._fragments = list(fragments or [])
        self._start_error = start_error

        self._running = False
        self.start_calls = 0
        self.close_calls = 0
        self.goto_urls: list[str] = []
        self.fetch_urls: list[str] = []
        self._last_page = ""

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> "FakeSession":
        self.start_calls += 1
        if self._start_error is not None:
            raise self._start_error
        self._running = True
        return self

    def close(self) -> None:
        self.close_calls += 1
        self._running = False

    def goto(self, url: str, **_kwargs: Any) -> None:
        assert self._running, "FakeSession.goto called before start()"
        self.goto_urls.append(url)
        if url.rstrip("/") == f"https://{self.host}":
            # Homepage warm-up (not part of the queued search pages).
            self._last_page = "<html><body>home</body></html>"
            return
        self._last_page = self._pages.pop(0) if self._pages else ""

    def content(self) -> str:
        assert self._running, "FakeSession.content called before start()"
        return self._last_page

    def fetch_text(self, url: str) -> str:
        assert self._running, "FakeSession.fetch_text called before start()"
        self.fetch_urls.append(url)
        return self._fragments.pop(0) if self._fragments else ""


def _make_bootstrap_html(
    *,
    ei: str = "ei-init-1",
    stkp: str = "stkp-init-1",
    elrc: str = "elrc-init-1",
    use_ce_elrc: bool = False,
    xsrf: str = "xsrf-secret-1",
    ved: str | None = "ved-1",
    srtst: str | None = "srtst-1",
) -> str:
    elrc_attr = f'data-ce-elrc="{elrc}"' if use_ce_elrc else f'data-elrc="{elrc}"'
    ved_attr = f' data-ved="{ved}"' if ved else ""
    srtst_attr = f' data-srtst="{srtst}"' if srtst else ""
    return (
        f'<div data-ei="{ei}" data-stkp="{stkp}" {elrc_attr} '
        f'data-xsrf-folif-token="{xsrf}"{ved_attr}{srtst_attr}></div>'
    )


def _make_fragment_html(
    body_text: str,
    *,
    thread_id: str | None = "tid-1",
    mstk: str | None = "mstk-1",
    ei: str | None = None,
    stkp: str | None = None,
    elrc: str | None = None,
    xsrf: str | None = None,
    citation_url: str | None = "https://example.org/doc",
    citation_label: str = "Example Docs",
    image_url: str | None = "https://encrypted-tbn0.gstatic.com/images?q=tbn:abc123",
    follow_ups: list[str] | None = None,
) -> str:
    attrs: list[str] = []
    if thread_id is not None:
        attrs.append(f'data-session-thread-id="{thread_id}"')
    if mstk is not None:
        attrs.append(f'data-mstk="{mstk}"')
    if ei is not None:
        attrs.append(f'data-ei="{ei}"')
    if stkp is not None:
        attrs.append(f'data-stkp="{stkp}"')
    if elrc is not None:
        attrs.append(f'data-elrc="{elrc}"')
    if xsrf is not None:
        attrs.append(f'data-xsrf-folif-token="{xsrf}"')

    parts = [f"<div {' '.join(attrs)}>", f'<div class="n6owBd"><p>{body_text}</p></div>']
    if citation_url:
        parts.append(
            f'<span class="NMq1me"><a href="{citation_url}">{citation_label}</a></span>'
        )
    if image_url:
        parts.append(f'<img src="{image_url}" alt="thumb" />')
    if follow_ups:
        for question in follow_ups:
            parts.append(f'<div class="zckduc">{question}</div>')
    parts.append("</div>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def test_resolve_host_precedence_and_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_MODE_HOST", raising=False)
    assert resolve_host() == "www.google.com"
    assert resolve_host("   ") == "www.google.com"
    assert resolve_host("https://www.google.co.jp/") == "www.google.co.jp"
    assert resolve_host("  HTTP://google.de///  ") == "google.de"

    monkeypatch.setenv("AI_MODE_HOST", " https://www.google.co.uk/ ")
    assert resolve_host() == "www.google.co.uk"
    assert resolve_host("   ") == "www.google.co.uk"
    assert resolve_host("https://custom.google.test/") == "custom.google.test"


def test_build_search_url() -> None:
    url = build_search_url("www.google.com", "python asyncio & queues")
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "www.google.com"
    assert parsed.path == "/search"
    assert qs["q"] == ["python asyncio & queues"]
    assert qs["udm"] == ["50"]
    assert "hl" not in qs

    url_hl = build_search_url("https://www.google.co.jp/", "rust", hl=" ja ")
    parsed_hl = urlparse(url_hl)
    qs_hl = parse_qs(parsed_hl.query)
    assert parsed_hl.netloc == "www.google.co.jp"
    assert qs_hl["udm"] == ["50"]
    assert qs_hl["hl"] == ["ja"]


def test_extract_attr_quotes_entities_boundaries_and_empty() -> None:
    sample = (
        '<div x-data-ei="wrong" data-ei="" data-ei="real&amp;ei" '
        "data-mstk='single &quot;quoted&quot; val' "
        'data-single="it\'s ok"></div>'
    )
    assert extract_attr(sample, "data-ei") == "real&ei"
    assert extract_attr(sample, "data-mstk") == 'single "quoted" val'
    assert extract_attr(sample, "data-single") == "it's ok"
    assert extract_attr(sample, "data-missing") is None
    assert extract_attr("", "data-ei") is None


# ---------------------------------------------------------------------------
# New search flow, persistence, and reload
# ---------------------------------------------------------------------------


def test_new_search_builds_requests_parses_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AI_MODE_HOST", raising=False)
    store_path = tmp_path / "nested" / "threads.json"

    created_sessions: list[FakeSession] = []

    def factory(**kwargs: Any) -> FakeSession:
        sess = FakeSession(
            **kwargs,
            pages=[_make_bootstrap_html(use_ce_elrc=True)],
            fragments=[
                _make_fragment_html(
                    "Python uses indentation for blocks.",
                    thread_id="thread-abc",
                    mstk="mstk-abc",
                    ei="ei-updated-1",
                    follow_ups=["How do decorators work?", "What is a generator?"],
                )
            ],
        )
        created_sessions.append(sess)
        return sess

    engine = AIEngine(
        proxy="  http://127.0.0.1:7890  ",
        host="https://www.google.co.uk/",
        hl="en",
        thread_store=store_path,
        browser_profile_dir=tmp_path / "profile",
        session_factory=factory,
    )

    assert not engine.browser_ready()
    result = engine.search("Explain Python syntax")
    assert engine.browser_ready()
    assert len(created_sessions) == 1

    sess = created_sessions[0]
    assert sess.host == "www.google.co.uk"
    assert sess.proxy == "http://127.0.0.1:7890"
    assert sess.profile_dir == tmp_path / "profile"
    assert len(sess.goto_urls) == 2
    assert sess.goto_urls[0] == "https://www.google.co.uk/"
    assert len(sess.fetch_urls) == 1

    search_qs = parse_qs(urlparse(sess.goto_urls[-1]).query)
    assert search_qs["q"] == ["Explain Python syntax"]
    assert search_qs["udm"] == ["50"]
    assert search_qs["hl"] == ["en"]

    folif_parsed = urlparse(sess.fetch_urls[0])
    assert folif_parsed.path == "/async/folif"
    folif_qs = parse_qs(folif_parsed.query)
    assert folif_qs["ei"] == ["ei-init-1"]
    assert folif_qs["yv"] == ["3"]
    assert folif_qs["udm"] == ["50"]
    assert folif_qs["hl"] == ["en"]
    assert folif_qs["stkp"] == ["stkp-init-1"]
    assert folif_qs["cs"] == ["0"]
    assert folif_qs["csuir"] == ["0"]
    assert folif_qs["elrc"] == ["elrc-init-1"]
    assert folif_qs["q"] == ["Explain Python syntax"]
    assert folif_qs["async"] == ["_fmt:adl,_xsrf:xsrf-secret-1"]
    assert folif_qs["ved"] == ["ved-1"]
    assert folif_qs["srtst"] == ["srtst-1"]
    assert "csui" not in folif_qs
    assert "mstk" not in folif_qs

    assert result.query == "Explain Python syntax"
    assert "Python uses indentation for blocks." in result.content
    assert len(result.citations) == 1
    assert result.citations[0].url == "https://example.org/doc"
    assert result.images == ["https://encrypted-tbn0.gstatic.com/images?q=tbn:abc123"]
    assert result.follow_up_questions == [
        "How do decorators work?",
        "What is a generator?",
    ]
    assert result.thread_id == "thread-abc"
    assert result.mstk == "mstk-abc"
    assert result.ei == "ei-updated-1"
    assert len(result.messages) == 2
    assert result.messages[0].role == "user"
    assert result.messages[0].content == "Explain Python syntax"
    assert result.messages[1].role == "assistant"
    assert result.messages[1].citations == result.citations
    assert result.messages[1].images == result.images

    # Verify persistence and reload in a second engine instance
    assert store_path.is_file()
    second_sessions: list[FakeSession] = []

    def second_factory(**kwargs: Any) -> FakeSession:
        s = FakeSession(
            **kwargs,
            fragments=[
                _make_fragment_html(
                    "Decorators wrap functions cleanly.",
                    thread_id="thread-abc",
                    mstk="mstk-abc-2",
                )
            ],
        )
        second_sessions.append(s)
        return s

    reloaded = AIEngine(thread_store=store_path, session_factory=second_factory)
    snap = reloaded.threads_snapshot()
    assert len(snap) == 1
    assert snap[0]["thread_id"] == "thread-abc"
    assert snap[0]["message_count"] == 2

    followup = reloaded.chat("How do decorators work?", thread_id="thread-abc")
    assert followup.thread_id == "thread-abc"
    assert followup.mstk == "mstk-abc-2"
    assert len(second_sessions[0].goto_urls) == 0
    assert len(second_sessions[0].fetch_urls) == 1


# ---------------------------------------------------------------------------
# Follow-up flows, state updates, message trimming, thread_id fallbacks
# ---------------------------------------------------------------------------


def test_followup_by_thread_id_and_mstk_and_message_trimming(tmp_path: Path) -> None:
    store_path = tmp_path / "threads.json"
    session = FakeSession(
        pages=[_make_bootstrap_html(ei="ei-1", stkp="stkp-1", elrc="elrc-1", xsrf="xsrf-1")],
        fragments=[
            _make_fragment_html(
                "Answer turn 1 about SQLite WAL mode.",
                thread_id="tid-wal",
                mstk="mstk-1",
            ),
            _make_fragment_html(
                "Answer turn 2 with refreshed tokens.",
                thread_id="tid-wal",
                mstk="mstk-2",
                ei="ei-2",
                stkp="stkp-2",
                elrc="elrc-2",
                xsrf="xsrf-2",
            ),
            _make_fragment_html(
                "Answer turn 3 via mstk lookup.",
                thread_id=None,
                mstk="mstk-3",
            ),
        ],
    )

    engine = AIEngine(thread_store=store_path, session_factory=lambda **_kw: session)

    r1 = engine.chat("What is SQLite WAL?")
    assert r1.thread_id == "tid-wal"
    assert r1.mstk == "mstk-1"
    assert len(session.goto_urls) == 2

    # Turn 2: follow-up by explicit thread_id (no goto!)
    r2 = engine.chat("What are its drawbacks?", thread_id="tid-wal")
    assert len(session.goto_urls) == 2
    assert len(session.fetch_urls) == 2

    q2 = parse_qs(urlparse(session.fetch_urls[1]).query)
    assert q2["csui"] == ["3"]
    assert q2["mstk"] == ["mstk-1"]
    assert q2["ei"] == ["ei-1"]
    assert q2["stkp"] == ["stkp-1"]
    assert q2["elrc"] == ["elrc-1"]
    assert q2["async"] == ["_fmt:adl,_xsrf:xsrf-1"]
    assert q2["q"] == ["What are its drawbacks?"]
    assert r2.mstk == "mstk-2"
    assert r2.ei == "ei-2"

    # Turn 3: follow-up by mstk (no thread_id) using updated tokens from turn 2
    r3 = engine.chat("How do checkpoints run?", mstk="mstk-2")
    assert len(session.goto_urls) == 2
    assert len(session.fetch_urls) == 3

    q3 = parse_qs(urlparse(session.fetch_urls[2]).query)
    assert q3["csui"] == ["3"]
    assert q3["mstk"] == ["mstk-2"]
    assert q3["ei"] == ["ei-2"]
    assert q3["stkp"] == ["stkp-2"]
    assert q3["elrc"] == ["elrc-2"]
    assert q3["async"] == ["_fmt:adl,_xsrf:xsrf-2"]
    assert r3.thread_id == "tid-wal"
    assert r3.mstk == "mstk-3"

    # Messages are trimmed to the last 4 (turns 2 and 3 only)
    snap = engine.threads_snapshot()
    assert len(snap) == 1
    assert snap[0]["message_count"] == 4
    stored = engine._threads["tid-wal"]
    assert [m.role for m in stored.messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert stored.messages[0].content == "What are its drawbacks?"
    assert stored.messages[2].content == "How do checkpoints run?"


def test_unknown_thread_or_mstk_starts_new_conversation_and_stable_mstk_id(
    tmp_path: Path,
) -> None:
    session = FakeSession(
        pages=[_make_bootstrap_html(), _make_bootstrap_html()],
        fragments=[
            _make_fragment_html(
                "Fresh conversation with mstk only.",
                thread_id=None,
                mstk="stable-mstk-token",
            ),
            _make_fragment_html(
                "Fresh conversation with neither id nor mstk.",
                thread_id=None,
                mstk=None,
            ),
        ],
    )
    engine = AIEngine(
        thread_store=tmp_path / "threads.json",
        session_factory=lambda **_kw: session,
    )

    r1 = engine.chat("First query", thread_id="nonexistent", mstk="unknown-mstk")
    assert len(session.goto_urls) == 2
    assert r1.thread_id is not None and len(r1.thread_id) > 0
    assert r1.mstk == "stable-mstk-token"

    # A second fresh engine seeing the same mstk derives the exact same stable thread_id
    session2 = FakeSession(
        pages=[_make_bootstrap_html()],
        fragments=[
            _make_fragment_html(
                "Another answer with same mstk.",
                thread_id=None,
                mstk="stable-mstk-token",
            )
        ],
    )
    engine2 = AIEngine(
        thread_store=tmp_path / "threads2.json",
        session_factory=lambda **_kw: session2,
    )
    r1_repeat = engine2.chat("First query")
    assert r1_repeat.thread_id == r1.thread_id

    # Without thread_id or mstk, falls back to uuid4 hex
    r2 = engine.chat("Second query")
    assert r2.thread_id is not None and len(r2.thread_id) == 32
    assert r2.mstk is None


# ---------------------------------------------------------------------------
# Thread resolution from message history
# ---------------------------------------------------------------------------


def test_resolve_thread_from_messages_assistant_query_memory_key_and_tolerance(
    tmp_path: Path,
) -> None:
    session = FakeSession(
        pages=[_make_bootstrap_html(), _make_bootstrap_html()],
        fragments=[
            _make_fragment_html(
                "Kubernetes schedules containers across worker nodes using kube-scheduler.",
                thread_id="tid-k8s",
                mstk="mstk-k8s",
            ),
            _make_fragment_html(
                "Rust guarantees memory safety without garbage collection via ownership rules.",
                thread_id="tid-rust",
                mstk="mstk-rust",
            ),
        ],
    )
    engine = AIEngine(
        thread_store=tmp_path / "threads.json",
        session_factory=lambda **_kw: session,
    )

    engine.chat("How does Kubernetes schedule pods?")
    engine.chat(
        "[wrapper prompt] Tell me about Rust ownership",
        memory_key="Explain Rust ownership rules",
    )

    # Match by assistant content (case/whitespace differences + substring >= 24 chars)
    matched_k8s = engine.resolve_thread_from_messages(
        [
            {"role": "user", "content": "Unrelated old prompt"},
            {
                "role": "assistant",
                "content": "  KUBERNETES   schedules containers across worker nodes  ",
            },
            {"role": "user", "content": "Follow up question"},
        ]
    )
    assert matched_k8s == "tid-k8s"

    # Match using ChatMessage objects
    matched_rust = engine.resolve_thread_from_messages(
        [
            ChatMessage(
                role="assistant",
                content="rust guarantees memory safety without garbage collection via ownership rules.",
            )
        ]
    )
    assert matched_rust == "tid-rust"

    # Match by user query (including memory_key) when no assistant message matches
    matched_by_memory_key = engine.resolve_thread_from_messages(
        [{"role": "user", "content": "  explain   rust ownership rules  "}]
    )
    assert matched_by_memory_key == "tid-rust"

    matched_by_query = engine.resolve_thread_from_messages(
        [{"role": "user", "content": "How does Kubernetes schedule pods?"}]
    )
    assert matched_by_query == "tid-k8s"

    # Short unrelated substring (< 24 chars) must NOT spuriously match
    assert (
        engine.resolve_thread_from_messages(
            [{"role": "assistant", "content": "containers across"}]
        )
        is None
    )
    assert engine.resolve_thread_from_messages([]) is None


# ---------------------------------------------------------------------------
# Error paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "marker",
    [
        "https://www.google.com/sorry/index",
        "Our systems have detected unusual traffic from your computer network.",
        '<div class="g-recaptcha"></div>',
        '<form id="captcha-form"></form>',
        "OUR SYSTEMS HAVE DETECTED automated queries",
    ],
)
def test_bootstrap_blocked_markers_raise_blocked_error(
    tmp_path: Path, marker: str
) -> None:
    session = FakeSession(pages=[f"<html><body>{marker}</body></html>"])
    engine = AIEngine(
        thread_store=tmp_path / "threads.json",
        session_factory=lambda **_kw: session,
    )
    with pytest.raises(BlockedError):
        engine.search("blocked query")


@pytest.mark.parametrize("marker", ["SG_REL", "error?emsg=SG_REL&code=1"])
def test_bootstrap_soft_block_raises_soft_blocked_error(
    tmp_path: Path, marker: str
) -> None:
    session = FakeSession(pages=[f"<html><body>{marker}</body></html>"])
    engine = AIEngine(
        thread_store=tmp_path / "threads.json",
        session_factory=lambda **_kw: session,
    )
    with pytest.raises(SoftBlockedError):
        engine.search("soft blocked query")


def test_bootstrap_missing_xsrf_raises_bootstrap_error(tmp_path: Path) -> None:
    session = FakeSession(pages=['<div data-ei="e1" data-stkp="s1"></div>'])
    engine = AIEngine(
        thread_store=tmp_path / "threads.json",
        session_factory=lambda **_kw: session,
    )
    with pytest.raises(BootstrapError):
        engine.search("missing token")


def test_fragment_errors_soft_block_blocked_and_empty_answer(tmp_path: Path) -> None:
    # Soft block in fragment
    s1 = FakeSession(pages=[_make_bootstrap_html()], fragments=["<div>emsg=SG_REL</div>"])
    e1 = AIEngine(thread_store=tmp_path / "t1.json", session_factory=lambda **_kw: s1)
    with pytest.raises(SoftBlockedError):
        e1.search("q")

    # Captcha block in fragment
    s2 = FakeSession(
        pages=[_make_bootstrap_html()],
        fragments=["<html><form id='captcha-form'></form></html>"],
    )
    e2 = AIEngine(thread_store=tmp_path / "t2.json", session_factory=lambda **_kw: s2)
    with pytest.raises(BlockedError):
        e2.search("q")

    # Empty parsed answer in fragment
    s3 = FakeSession(
        pages=[_make_bootstrap_html()],
        fragments=['<div data-mstk="m1"><script>ignored()</script></div>'],
    )
    e3 = AIEngine(thread_store=tmp_path / "t3.json", session_factory=lambda **_kw: s3)
    with pytest.raises(IncompleteAnswerError):
        e3.search("q")


# ---------------------------------------------------------------------------
# Lifecycle, limits, store management, corrupt store, env store, logging
# ---------------------------------------------------------------------------


def test_browser_lifecycle_and_start_error_propagation(tmp_path: Path) -> None:
    sessions: list[FakeSession] = []

    def factory(**kwargs: Any) -> FakeSession:
        s = FakeSession(**kwargs)
        sessions.append(s)
        return s

    engine = AIEngine(thread_store=tmp_path / "threads.json", session_factory=factory)
    assert engine.browser_ready() is False

    # rotate_cookies is a no-op
    assert engine.rotate_cookies() is None

    # warm_browser starts the session
    assert engine.warm_browser() is True
    assert engine.browser_ready() is True
    assert len(sessions) == 1
    assert sessions[0].start_calls == 1

    # Calling warm_browser again reuses the running session
    assert engine.warm_browser() is True
    assert sessions[0].start_calls == 1

    # close_browser is idempotent
    engine.close_browser()
    assert engine.browser_ready() is False
    assert sessions[0].close_calls == 1
    engine.close_browser()
    assert sessions[0].close_calls == 1

    # reset_browser closes and clears handle so next warm creates a new session
    assert engine.warm_browser() is True
    assert len(sessions) == 2
    assert engine.reset_browser() is True
    assert engine.browser_ready() is False
    assert sessions[1].close_calls == 1

    # Start errors propagate cleanly
    failing = AIEngine(
        thread_store=tmp_path / "threads2.json",
        session_factory=lambda **kw: FakeSession(
            **kw, start_error=BrowserLaunchError("no chrome")
        ),
    )
    with pytest.raises(BrowserLaunchError):
        failing.warm_browser()
    assert failing.browser_ready() is False


def test_corrupt_store_ttl_max_threads_and_clear_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Corrupt JSON does not crash init
    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_text("{not valid json!!!", encoding="utf-8")

    engine = AIEngine(
        thread_store=corrupt_path,
        verbose=True,
        session_factory=lambda **kw: FakeSession(**kw),
    )
    assert engine.threads_snapshot() == []

    # Store with 26 fresh threads + 1 expired thread -> drops expired + keeps 24 newest
    now = time.time()
    threads_data = [
        {
            "thread_id": "expired-tid",
            "mstk": "m-exp",
            "ei": "e-exp",
            "stkp": "s-exp",
            "elrc": "l-exp",
            "xsrf_folif": "x-exp",
            "query": "ancient query",
            "updated_at": now - (8 * 24 * 60 * 60),
            "messages": [{"role": "user", "content": "ancient", "citations": [], "images": []}],
        }
    ]
    for i in range(26):
        threads_data.append(
            {
                "thread_id": f"tid-{i}",
                "mstk": f"m-{i}",
                "ei": f"e-{i}",
                "stkp": f"s-{i}",
                "elrc": f"l-{i}",
                "xsrf_folif": f"x-{i}",
                "query": f"query {i}",
                "updated_at": now - (30 - i),
                "messages": [],
            }
        )

    env_store = tmp_path / "env_threads.json"
    env_store.write_text(
        json.dumps({"version": 1, "threads": threads_data}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AI_MODE_THREAD_STORE", str(env_store))

    session = FakeSession(
        pages=[_make_bootstrap_html(xsrf="super-secret-xsrf-token")],
        fragments=[_make_fragment_html("Verbose answer body.", thread_id="tid-new", mstk="secret-mstk")],
    )
    env_engine = AIEngine(verbose=True, session_factory=lambda **_kw: session)
    snap = env_engine.threads_snapshot()
    assert len(snap) == 24
    snap_ids = [item["thread_id"] for item in snap]
    assert "expired-tid" not in snap_ids
    assert "tid-0" not in snap_ids
    assert "tid-1" not in snap_ids
    assert "tid-2" in snap_ids
    assert "tid-25" in snap_ids

    # Verbose search must never print tokens to stdout/stderr
    env_engine.search("check verbose logging")
    captured = capsys.readouterr()
    assert "super-secret-xsrf-token" not in captured.err
    assert "super-secret-xsrf-token" not in captured.out
    assert "secret-mstk" not in captured.err
    assert "secret-mstk" not in captured.out

    # clear_threads clears memory, indexes, and persists empty store
    env_engine.clear_threads()
    assert env_engine.threads_snapshot() == []
    assert env_engine.resolve_thread_from_messages([{"role": "user", "content": "query 25"}]) is None
    persisted = json.loads(env_store.read_text(encoding="utf-8"))
    assert persisted["threads"] == []
