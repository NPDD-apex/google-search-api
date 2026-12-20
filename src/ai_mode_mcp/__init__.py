"""Google Search API — an independent browser-backed gateway to Google AI Mode.

Public surface: :class:`AIEngine`, result models and configuration helpers.
"""

from .engine import AIEngine
from .models import Citation, SearchResult, ThreadState

__all__ = ["AIEngine", "Citation", "SearchResult", "ThreadState"]
__version__ = "0.1.0"
