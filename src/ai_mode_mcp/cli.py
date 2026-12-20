"""Command-line single-query client for the browser-backed AI Mode engine."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .config import load_config
from .engine import AIEngine


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-mode-cli",
        description="Ask Google AI Mode a question and print the answer as Markdown.",
    )
    parser.add_argument("query", nargs="+", help="search query text")
    parser.add_argument("-c", "--cookie-file", default=None, help="cookie JSON file (optional)")
    parser.add_argument("--proxy", default=None, help="HTTP proxy URL, e.g. http://127.0.0.1:10808")
    parser.add_argument("--host", default=None, help="Google host (default www.google.com)")
    parser.add_argument("--hl", default=None, help="language code passed to upstream")
    parser.add_argument("--thread-store", default=None, help="thread state JSON path")
    parser.add_argument("--json", action="store_true", dest="as_json", help="print full JSON result")
    parser.add_argument("-v", "--verbose", action="store_true", help="verbose engine logging")
    return parser


def _print_human(result) -> None:
    print(result.content)
    if result.citations:
        print("\n--- citations ---")
        for citation in result.citations:
            title = f" | {citation.title}" if citation.title else ""
            print(f"[{citation.index}] {citation.url}{title}")
    if result.images:
        print("\n--- images ---")
        for url in result.images[:10]:
            print(url)
    if result.thread_id:
        print(f"\nthread_id: {result.thread_id}")
    if result.mstk:
        print(f"mstk: {result.mstk[:48]}...")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    cfg = load_config()
    cookie_file = args.cookie_file or cfg.get("cookie_file") or "cookies.json"
    thread_store = args.thread_store or cfg.get("thread_store")
    engine = AIEngine(
        Path(str(cookie_file)),
        verbose=bool(args.verbose or cfg.get("verbose")),
        proxy=args.proxy if args.proxy is not None else cfg.get("proxy"),
        host=args.host or cfg.get("host"),
        hl=args.hl if args.hl is not None else cfg.get("hl"),
        thread_store=thread_store,
    )
    query = " ".join(args.query).strip()
    if not query:
        print("error: empty query", file=sys.stderr)
        return 2
    try:
        result = engine.search(query)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            engine.close_browser()
        except Exception:  # noqa: BLE001
            pass

    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        _print_human(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
