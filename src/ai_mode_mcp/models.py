"""Data models and exception hierarchy for ai_mode_mcp."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class Citation:
    """Reference link attached to a response or message."""

    index: int
    url: str
    title: Optional[str] = None


@dataclass
class ChatMessage:
    """Single message turn in a conversation thread."""

    role: str
    content: str
    citations: list[Citation] = field(default_factory=list)
    images: list[str] = field(default_factory=list)


@dataclass
class SearchResult:
    """Structured result returned for an AI Mode search query."""

    query: str
    content: str
    citations: list[Citation] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    follow_up_questions: list[str] = field(default_factory=list)
    thread_id: Optional[str] = None
    mstk: Optional[str] = None
    ei: Optional[str] = None
    messages: list[ChatMessage] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this SearchResult into a plain JSON-compatible dictionary."""
        return {
            "query": self.query,
            "content": self.content,
            "citations": [
                {"index": c.index, "url": c.url, "title": c.title}
                for c in self.citations
            ],
            "images": list(self.images),
            "follow_up_questions": list(self.follow_up_questions),
            "thread_id": self.thread_id,
            "mstk": self.mstk,
            "ei": self.ei,
            "messages": [
                {
                    "role": m.role,
                    "content": m.content,
                    "citations": [
                        {"index": c.index, "url": c.url, "title": c.title}
                        for c in m.citations
                    ],
                    "images": list(m.images),
                }
                for m in self.messages
            ],
        }


@dataclass
class ThreadState:
    """Persistent state required to continue a multi-turn thread."""

    thread_id: str
    mstk: str
    ei: str
    stkp: str
    elrc: str
    xsrf_folif: str
    query: str
    messages: list[ChatMessage] = field(default_factory=list)
    updated_at: float = 0.0


class AIError(Exception):
    """Base error for AI Mode operations."""


class CookieExpiredError(AIError):
    """Raised when Google authentication cookies have expired."""


class RateLimitError(AIError):
    """Raised when upstream rate limits or blocks a request."""


class IncompleteAnswerError(RateLimitError):
    """Raised when an upstream response is truncated or incomplete."""
