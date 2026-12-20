"""Browser-backed Google AI Mode client engine."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import html as html_lib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Callable, Sequence
from urllib.parse import quote_plus, urlencode
import uuid

from .browser import BrowserLaunchError, ChromeSession
from .models import (
    AIError,
    ChatMessage,
    Citation,
    CookieExpiredError,
    IncompleteAnswerError,
    RateLimitError,
    SearchResult,
    ThreadState,
)
from .parser import ParsedAnswer, parse_answer

DEFAULT_HOST = "www.google.com"
DEFAULT_THREAD_STORE = ".ai_mode_threads.json"
STORE_VERSION = 1
MAX_THREADS = 24
MAX_THREAD_MESSAGES = 4
THREAD_TTL_SECONDS = 7 * 24 * 60 * 60
FINGERPRINT_PREFIX_LEN = 120
FINGERPRINT_MIN_SUBSTRING_LEN = 24

_BLOCKED_MARKERS: tuple[str, ...] = (
    "google.com/sorry",
    "unusual traffic",
    "recaptcha",
    "captcha-form",
    "our systems have detected",
)

_SOFT_BLOCKED_MARKERS: tuple[str, ...] = (
    "emsg=SG_REL",
    "SG_REL",
)

_WHITESPACE_RE = re.compile(r"\s+")


class BlockedError(AIError):
    """Raised when Google serves a CAPTCHA or unusual-traffic block page."""


class BootstrapError(AIError):
    """Raised when the search bootstrap page is missing required AI Mode tokens."""


class SoftBlockedError(AIError):
    """Raised when Google returns an automation soft-block marker (SG_REL)."""


def _clean_host(raw: str | None) -> str:
    """Strip whitespace, URL scheme, and trailing slashes from a host string."""
    if raw is None:
        return ""
    value = str(raw).strip()
    lowered = value.lower()
    if lowered.startswith("https://"):
        value = value[8:]
    elif lowered.startswith("http://"):
        value = value[7:]
    return value.strip().rstrip("/")


def resolve_host(host: str | None = None) -> str:
    """Resolve the Google host from explicit arg, AI_MODE_HOST env, or default."""
    cleaned = _clean_host(host)
    if cleaned:
        return cleaned

    env_cleaned = _clean_host(os.environ.get("AI_MODE_HOST"))
    if env_cleaned:
        return env_cleaned

    return DEFAULT_HOST


def build_search_url(host: str, query: str, hl: str | None = None) -> str:
    """Build the Google AI Mode search bootstrap URL (udm=50)."""
    clean_host = _clean_host(host) or resolve_host(None)
    url = f"https://{clean_host}/search?q={quote_plus(query)}&udm=50"
    if hl is not None and str(hl).strip():
        url += f"&hl={quote_plus(str(hl).strip())}"
    return url


def extract_attr(html: str, name: str) -> str | None:
    """Return the first non-empty unescaped value of HTML attribute *name*, or None."""
    if not html or not name:
        return None
    pattern = re.compile(
        rf"""(?<![A-Za-z0-9_:-]){re.escape(name)}\s*=\s*(?:"([^"]*)"|'([^']*)')""",
        re.IGNORECASE,
    )
    for match in pattern.finditer(html):
        raw = match.group(1) if match.group(1) is not None else match.group(2)
        if not raw:
            continue
        unescaped = html_lib.unescape(raw)
        if unescaped.strip():
            return unescaped
    return None


def _normalize_fingerprint(text: str) -> str:
    """Normalize text for tolerant thread-resume matching."""
    if not text:
        return ""
    collapsed = _WHITESPACE_RE.sub(" ", text).strip().lower()
    return collapsed[:FINGERPRINT_PREFIX_LEN]


def _fingerprints_match(left: str, right: str) -> bool:
    """Return True if two normalized fingerprints match exactly or by containment."""
    if not left or not right:
        return False
    if left == right:
        return True
    if (
        len(left) >= FINGERPRINT_MIN_SUBSTRING_LEN
        and len(right) >= FINGERPRINT_MIN_SUBSTRING_LEN
    ):
        return (left in right) or (right in left)
    return False


def _has_blocked_marker(html: str) -> bool:
    lowered = html.lower()
    return any(marker in lowered for marker in _BLOCKED_MARKERS)


def _has_soft_blocked_marker(html: str) -> bool:
    return any(marker in html for marker in _SOFT_BLOCKED_MARKERS)


def _stable_thread_id_from_mstk(mstk: str) -> str:
    return hashlib.sha256(mstk.encode("utf-8")).hexdigest()[:24]


def _serialize_message(msg: ChatMessage) -> dict[str, Any]:
    return {
        "role": msg.role,
        "content": msg.content,
        "citations": [
            {"index": c.index, "url": c.url, "title": c.title}
            for c in msg.citations
        ],
        "images": list(msg.images),
    }


def _deserialize_message(raw: Any) -> ChatMessage | None:
    if not isinstance(raw, dict):
        return None
    role = raw.get("role")
    content = raw.get("content")
    if not isinstance(role, str) or not isinstance(content, str):
        return None

    citations: list[Citation] = []
    raw_citations = raw.get("citations")
    if isinstance(raw_citations, list):
        for item in raw_citations:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            if not isinstance(url, str) or not url:
                continue
            raw_idx = item.get("index", len(citations) + 1)
            try:
                idx = int(raw_idx)
            except (TypeError, ValueError):
                idx = len(citations) + 1
            title = item.get("title")
            citations.append(
                Citation(
                    index=idx,
                    url=url,
                    title=str(title) if title is not None else None,
                )
            )

    images: list[str] = []
    raw_images = raw.get("images")
    if isinstance(raw_images, list):
        images = [str(img) for img in raw_images if isinstance(img, str) and img]

    return ChatMessage(
        role=role,
        content=content,
        citations=citations,
        images=images,
    )


def _serialize_thread(state: ThreadState) -> dict[str, Any]:
    return {
        "thread_id": state.thread_id,
        "mstk": state.mstk,
        "ei": state.ei,
        "stkp": state.stkp,
        "elrc": state.elrc,
        "xsrf_folif": state.xsrf_folif,
        "query": state.query,
        "updated_at": state.updated_at,
        "messages": [
            _serialize_message(m) for m in state.messages[-MAX_THREAD_MESSAGES:]
        ],
    }


def _deserialize_thread(raw: Any) -> ThreadState | None:
    if not isinstance(raw, dict):
        return None
    thread_id = raw.get("thread_id")
    if not isinstance(thread_id, str) or not thread_id.strip():
        return None

    messages: list[ChatMessage] = []
    raw_messages = raw.get("messages")
    if isinstance(raw_messages, list):
        for item in raw_messages:
            msg = _deserialize_message(item)
            if msg is not None:
                messages.append(msg)
    messages = messages[-MAX_THREAD_MESSAGES:]

    raw_updated = raw.get("updated_at", 0.0)
    try:
        updated_at = float(raw_updated)
    except (TypeError, ValueError):
        updated_at = 0.0

    return ThreadState(
        thread_id=thread_id,
        mstk=str(raw.get("mstk") or ""),
        ei=str(raw.get("ei") or ""),
        stkp=str(raw.get("stkp") or ""),
        elrc=str(raw.get("elrc") or ""),
        xsrf_folif=str(raw.get("xsrf_folif") or ""),
        query=str(raw.get("query") or ""),
        messages=messages,
        updated_at=updated_at,
    )


def _extract_message_pair(msg: Any) -> tuple[str, str]:
    if isinstance(msg, ChatMessage):
        return msg.role.strip().lower(), msg.content
    if isinstance(msg, dict):
        role = str(msg.get("role") or "").strip().lower()
        content = msg.get("content")
        if isinstance(content, str):
            return role, content
        return role, ""
    return "", ""


class AIEngine:
    """Browser-first client for Google AI Mode search and multi-turn chat."""

    def __init__(
        self,
        cookie_file: str | Path = "cookies.json",
        *,
        verbose: bool = False,
        proxy: str | None = None,
        host: str | None = None,
        thread_store: str | Path | None = None,
        hl: str | None = None,
        browser_profile_dir: str | Path | None = None,
        session_factory: Callable[..., ChromeSession] | None = None,
    ) -> None:
        self.cookie_file = Path(cookie_file)
        self.verbose = bool(verbose)
        self.proxy = proxy.strip() if isinstance(proxy, str) and proxy.strip() else None
        self.host = resolve_host(host)
        self.hl = hl.strip() if isinstance(hl, str) and hl.strip() else None
        self._profile_dir = browser_profile_dir
        self._session_factory: Callable[..., ChromeSession] = (
            session_factory or ChromeSession
        )
        self._session: ChromeSession | None = None
        self._home_warmed = False

        self.thread_store = self._resolve_thread_store_path(thread_store)
        self._threads: OrderedDict[str, ThreadState] = OrderedDict()
        self._content_index: OrderedDict[str, str] = OrderedDict()
        self._query_index: OrderedDict[str, str] = OrderedDict()

        self._load_threads()

    @staticmethod
    def _resolve_thread_store_path(thread_store: str | Path | None) -> Path:
        if thread_store is not None and str(thread_store).strip():
            return Path(thread_store).expanduser()
        env_store = (os.environ.get("AI_MODE_THREAD_STORE") or "").strip()
        if env_store:
            return Path(env_store).expanduser()
        return Path.cwd() / DEFAULT_THREAD_STORE

    def _log(self, message: str) -> None:
        if self.verbose:
            sys.stderr.write(f"[AIEngine] {message}\n")

    # ------------------------------------------------------------------
    # Browser lifecycle
    # ------------------------------------------------------------------

    def _ensure_session(self) -> ChromeSession:
        created = False
        if self._session is None:
            self._session = self._session_factory(
                host=self.host,
                proxy=self.proxy,
                profile_dir=self._profile_dir,
                verbose=self.verbose,
            )
            created = True
        if not self._session.running:
            try:
                self._session.start()
            except Exception:
                if created:
                    self._session = None
                raise
        return self._session

    def warm_browser(self) -> bool:
        """Ensure the underlying ChromeSession is started."""
        self._ensure_session()
        return True

    def browser_ready(self) -> bool:
        """Return True when a browser session exists and is currently running."""
        return self._session is not None and bool(self._session.running)

    def close_browser(self) -> None:
        """Quietly close the active browser session if present (idempotent)."""
        session = self._session
        self._session = None
        self._home_warmed = False
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    def reset_browser(self) -> bool:
        """Close the active browser session and clear its cached handle."""
        self.close_browser()
        return True

    def rotate_cookies(self) -> None:
        """No-op kept for API compatibility in the browser-first engine."""
        return None

    # ------------------------------------------------------------------
    # Thread persistence & indexing
    # ------------------------------------------------------------------

    def _index_thread(
        self,
        state: ThreadState,
        *,
        user_key_source: str | None = None,
    ) -> None:
        q_source = user_key_source if user_key_source is not None else state.query
        q_norm = _normalize_fingerprint(q_source)
        if q_norm:
            self._query_index[q_norm] = state.thread_id
            self._query_index.move_to_end(q_norm)

        last_assistant_text = self._last_assistant_content(state)
        a_norm = _normalize_fingerprint(last_assistant_text)
        if a_norm:
            self._content_index[a_norm] = state.thread_id
            self._content_index.move_to_end(a_norm)

    @staticmethod
    def _last_assistant_content(state: ThreadState) -> str:
        for msg in reversed(state.messages):
            if msg.role.strip().lower() == "assistant" and msg.content.strip():
                return msg.content
        return ""

    def _prune_threads(self, now: float | None = None) -> None:
        current = time.time() if now is None else now
        expired_ids = [
            tid
            for tid, state in self._threads.items()
            if state.updated_at <= 0
            or (current - state.updated_at) > THREAD_TTL_SECONDS
        ]
        for tid in expired_ids:
            self._threads.pop(tid, None)

        while len(self._threads) > MAX_THREADS:
            self._threads.popitem(last=False)

        live_ids = set(self._threads.keys())
        for index in (self._content_index, self._query_index):
            stale = [k for k, tid in index.items() if tid not in live_ids]
            for k in stale:
                index.pop(k, None)

    def _load_threads(self) -> None:
        path = self.thread_store
        if not path.is_file():
            return
        try:
            raw_text = path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
        except Exception:
            self._log("Ignoring missing or unreadable thread store.")
            return

        if not isinstance(payload, dict):
            return

        raw_threads = payload.get("threads")
        entries: list[Any] = []
        if isinstance(raw_threads, list):
            entries = raw_threads
        elif isinstance(raw_threads, dict):
            entries = list(raw_threads.values())

        for item in entries:
            state = _deserialize_thread(item)
            if state is None:
                continue
            self._threads[state.thread_id] = state

        self._prune_threads()
        self._content_index.clear()
        self._query_index.clear()
        for state in self._threads.values():
            self._index_thread(state)

    def _save_threads(self) -> None:
        self._prune_threads()
        path = self.thread_store
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": STORE_VERSION,
            "threads": [_serialize_thread(s) for s in self._threads.values()],
        }
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(path.parent),
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(serialized)
                tmp_file.flush()
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def clear_threads(self) -> None:
        """Clear all in-memory threads and fingerprint indexes, and persist."""
        self._threads.clear()
        self._content_index.clear()
        self._query_index.clear()
        self._save_threads()

    def threads_snapshot(self) -> list[dict[str, Any]]:
        """Return a summary list of all live threads."""
        self._prune_threads()
        return [
            {
                "thread_id": state.thread_id,
                "query": state.query,
                "updated_at": state.updated_at,
                "message_count": len(state.messages),
            }
            for state in self._threads.values()
        ]

    # ------------------------------------------------------------------
    # Bootstrap & /async/folif helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_bootstrap_tokens(page_html: str) -> dict[str, str]:
        # A rendered AI Mode page can contain words like "recaptcha" or "/sorry/" inside
        # its scripts. The presence of the AI Mode xsrf token is the reliable signal
        # that this is a real search page; only classify block pages when it is absent.
        xsrf_folif = (extract_attr(page_html, "data-xsrf-folif-token") or "").strip()
        if not xsrf_folif:
            if _has_soft_blocked_marker(page_html):
                raise SoftBlockedError("Google returned an automation soft-block (SG_REL).")
            if _has_blocked_marker(page_html):
                raise BlockedError("Google returned a CAPTCHA or unusual-traffic block page.")
            raise BootstrapError(
                "Search page is missing required AI Mode token (data-xsrf-folif-token)."
            )

        ei = (extract_attr(page_html, "data-ei") or "").strip()
        stkp = (extract_attr(page_html, "data-stkp") or "").strip()
        elrc = (
            extract_attr(page_html, "data-elrc")
            or extract_attr(page_html, "data-ce-elrc")
            or ""
        ).strip()
        ved = (extract_attr(page_html, "data-ved") or "").strip()
        srtst = (extract_attr(page_html, "data-srtst") or "").strip()

        return {
            "ei": ei,
            "stkp": stkp,
            "elrc": elrc,
            "xsrf_folif": xsrf_folif,
            "ved": ved,
            "srtst": srtst,
        }

    def _build_folif_url(
        self,
        *,
        query: str,
        ei: str,
        stkp: str,
        elrc: str,
        xsrf: str,
        ved: str = "",
        srtst: str = "",
        is_followup: bool = False,
        mstk: str = "",
    ) -> str:
        params: list[tuple[str, str]] = [
            ("ei", ei),
            ("yv", "3"),
            ("udm", "50"),
        ]
        if self.hl:
            params.append(("hl", self.hl))
        params.extend(
            [
                ("stkp", stkp),
                ("cs", "0"),
                ("csuir", "0"),
                ("elrc", elrc),
            ]
        )
        if is_followup:
            params.append(("csui", "3"))
            if mstk:
                params.append(("mstk", mstk))
        params.append(("q", query))
        params.append(("async", f"_fmt:adl,_xsrf:{xsrf}"))
        if ved:
            params.append(("ved", ved))
        if srtst:
            params.append(("srtst", srtst))

        return f"https://{self.host}/async/folif?{urlencode(params)}"

    @staticmethod
    def _parse_folif_fragment(fragment: str) -> ParsedAnswer:
        if _has_soft_blocked_marker(fragment):
            raise SoftBlockedError("AI Mode fragment returned soft-block marker (SG_REL).")
        if _has_blocked_marker(fragment):
            raise BlockedError("AI Mode fragment returned a CAPTCHA/block page.")
        parsed = parse_answer(fragment)
        if not parsed.content.strip():
            raise IncompleteAnswerError("AI Mode response fragment contained no answer text.")
        return parsed

    # ------------------------------------------------------------------
    # Search / Chat / Thread Resolution
    # ------------------------------------------------------------------

    def _resolve_existing_state(
        self,
        *,
        thread_id: str | None,
        mstk: str | None,
    ) -> ThreadState | None:
        self._prune_threads()
        if thread_id and thread_id in self._threads:
            return self._threads[thread_id]
        if mstk:
            for candidate in reversed(self._threads.values()):
                if candidate.mstk and candidate.mstk == mstk:
                    return candidate
        return None

    def search(self, query: str) -> SearchResult:
        """Run a standalone AI Mode search query."""
        return self.chat(query)

    def chat(
        self,
        message: str,
        *,
        thread_id: str | None = None,
        mstk: str | None = None,
        memory_key: str | None = None,
    ) -> SearchResult:
        """Send an AI Mode query, starting a new thread or continuing an existing one."""
        state = self._resolve_existing_state(thread_id=thread_id, mstk=mstk)
        session = self._ensure_session()

        if state is not None:
            self._log(f"Sending follow-up request on host {self.host}")
            prev_mstk = state.mstk
            prev_ei = state.ei
            prev_stkp = state.stkp
            prev_elrc = state.elrc
            prev_xsrf = state.xsrf_folif

            folif_url = self._build_folif_url(
                query=message,
                ei=state.ei,
                stkp=state.stkp,
                elrc=state.elrc,
                xsrf=state.xsrf_folif,
                is_followup=True,
                mstk=state.mstk,
            )
            fragment = session.fetch_text(folif_url)
        else:
            self._log(f"Starting new AI Mode search on host {self.host}")
            if not self._home_warmed:
                # A cold profile that jumps straight to /search is often redirected
                # to the CAPTCHA page; visiting the homepage first avoids that.
                session.goto(f"https://{self.host}/")
                time.sleep(1.0)
                self._home_warmed = True
            search_url = build_search_url(self.host, message, hl=self.hl)
            session.goto(search_url)
            page_html = session.content()
            tokens = self._extract_bootstrap_tokens(page_html)

            prev_mstk = ""
            prev_ei = tokens["ei"]
            prev_stkp = tokens["stkp"]
            prev_elrc = tokens["elrc"]
            prev_xsrf = tokens["xsrf_folif"]

            folif_url = self._build_folif_url(
                query=message,
                ei=tokens["ei"],
                stkp=tokens["stkp"],
                elrc=tokens["elrc"],
                xsrf=tokens["xsrf_folif"],
                ved=tokens["ved"],
                srtst=tokens["srtst"],
                is_followup=False,
            )
            fragment = session.fetch_text(folif_url)

        parsed = self._parse_folif_fragment(fragment)

        new_mstk = (extract_attr(fragment, "data-mstk") or "").strip() or prev_mstk
        new_ei = (extract_attr(fragment, "data-ei") or "").strip() or prev_ei
        new_stkp = (extract_attr(fragment, "data-stkp") or "").strip() or prev_stkp
        new_elrc = (
            extract_attr(fragment, "data-elrc")
            or extract_attr(fragment, "data-ce-elrc")
            or ""
        ).strip() or prev_elrc
        new_xsrf = (
            extract_attr(fragment, "data-xsrf-folif-token") or ""
        ).strip() or prev_xsrf
        frag_thread_id = (
            extract_attr(fragment, "data-session-thread-id") or ""
        ).strip()

        if frag_thread_id:
            resolved_thread_id = frag_thread_id
        elif state is not None:
            resolved_thread_id = state.thread_id
        elif new_mstk:
            resolved_thread_id = _stable_thread_id_from_mstk(new_mstk)
        else:
            resolved_thread_id = uuid.uuid4().hex

        user_message = ChatMessage(role="user", content=message)
        assistant_message = ChatMessage(
            role="assistant",
            content=parsed.content,
            citations=list(parsed.citations),
            images=list(parsed.images),
        )
        now = time.time()

        effective_query = memory_key or message

        if state is not None:
            old_tid = state.thread_id
            if resolved_thread_id != old_tid:
                self._threads.pop(old_tid, None)
                state.thread_id = resolved_thread_id
            state.mstk = new_mstk
            state.ei = new_ei
            state.stkp = new_stkp
            state.elrc = new_elrc
            state.xsrf_folif = new_xsrf
            state.query = effective_query
            state.messages.extend([user_message, assistant_message])
            state.messages = state.messages[-MAX_THREAD_MESSAGES:]
            state.updated_at = now
        else:
            state = ThreadState(
                thread_id=resolved_thread_id,
                mstk=new_mstk,
                ei=new_ei,
                stkp=new_stkp,
                elrc=new_elrc,
                xsrf_folif=new_xsrf,
                query=effective_query,
                messages=[user_message, assistant_message][-MAX_THREAD_MESSAGES:],
                updated_at=now,
            )

        self._threads[state.thread_id] = state
        self._threads.move_to_end(state.thread_id)
        self._index_thread(state, user_key_source=memory_key or message)
        self._save_threads()

        return SearchResult(
            query=message,
            content=parsed.content,
            citations=list(parsed.citations),
            images=list(parsed.images),
            follow_up_questions=list(parsed.follow_up_questions),
            thread_id=state.thread_id,
            mstk=state.mstk or None,
            ei=state.ei or None,
            messages=[user_message, assistant_message],
        )

    def resolve_thread_from_messages(
        self,
        messages: Sequence[dict[str, Any] | ChatMessage],
    ) -> str | None:
        """Find the most recent stored thread matching the given message history."""
        self._prune_threads()
        if not self._threads or not messages:
            return None

        last_assistant = ""
        last_user = ""
        for msg in messages:
            role, content = _extract_message_pair(msg)
            norm = _normalize_fingerprint(content)
            if not norm:
                continue
            if role == "assistant":
                last_assistant = norm
            elif role == "user":
                last_user = norm

        if last_assistant:
            for state in reversed(self._threads.values()):
                state_assistant = _normalize_fingerprint(
                    self._last_assistant_content(state)
                )
                if _fingerprints_match(last_assistant, state_assistant):
                    return state.thread_id
            for key, tid in reversed(self._content_index.items()):
                if tid in self._threads and _fingerprints_match(last_assistant, key):
                    return tid

        if last_user:
            for state in reversed(self._threads.values()):
                if _fingerprints_match(last_user, _normalize_fingerprint(state.query)):
                    return state.thread_id
                for key, tid in reversed(self._query_index.items()):
                    if tid == state.thread_id and _fingerprints_match(last_user, key):
                        return state.thread_id

        return None


__all__ = [
    "AIEngine",
    "AIError",
    "BlockedError",
    "BootstrapError",
    "BrowserLaunchError",
    "CookieExpiredError",
    "IncompleteAnswerError",
    "RateLimitError",
    "SoftBlockedError",
    "build_search_url",
    "extract_attr",
    "resolve_host",
]
