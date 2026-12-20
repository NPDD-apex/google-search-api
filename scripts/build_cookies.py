#!/usr/bin/env python3
"""Standalone utility to convert cookie exports or NAME=VALUE text into cookies.json."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Sequence

_REQUIRED_COOKIES: tuple[str, ...] = ("__Secure-1PSID", "__Secure-1PSIDTS")


def _from_obj(obj: Any) -> dict[str, str]:
    """Extract cookie name -> value pairs from a decoded JSON object or array."""
    cookies: dict[str, str] = {}
    if isinstance(obj, dict):
        if "name" in obj and "value" in obj and isinstance(obj["name"], str):
            name = obj["name"].strip()
            value = obj["value"]
            if name and value is not None:
                cookies[name] = str(value)
            return cookies

        for key, value in obj.items():
            if isinstance(key, str) and isinstance(value, str):
                name = key.strip()
                if name:
                    cookies[name] = value
        return cookies

    if isinstance(obj, list):
        for item in obj:
            if (
                isinstance(item, dict)
                and "name" in item
                and "value" in item
                and isinstance(item["name"], str)
                and item["value"] is not None
            ):
                name = item["name"].strip()
                if name:
                    cookies[name] = str(item["value"])
        return cookies

    return cookies


def _from_lines(text: str | Iterable[str]) -> dict[str, str]:
    """Parse NAME=VALUE lines, ignoring blanks and # comments."""
    lines = text.splitlines() if isinstance(text, str) else text
    cookies: dict[str, str] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            cookies[name] = value
    return cookies


def parse_cookies(raw_text: str) -> dict[str, str]:
    """Parse cookies by trying JSON first and falling back to line mode."""
    try:
        decoded = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        return _from_lines(raw_text)
    return _from_obj(decoded)


def _read_stdin_until_blank() -> str:
    """Prompt the user and read lines from stdin until a blank line or EOF."""
    print(
        "Paste cookies (JSON or NAME=VALUE lines), then enter a blank line:",
        file=sys.stderr,
    )
    lines: list[str] = []
    while True:
        line = sys.stdin.readline()
        if not line or not line.strip():
            break
        lines.append(line)
    return "".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for building cookies.json."""
    parser = argparse.ArgumentParser(
        description="Build a Cookie-Editor style cookies.json file from JSON or NAME=VALUE input."
    )
    parser.add_argument(
        "src",
        nargs="?",
        default=None,
        help="Input JSON or text file (omit to read interactively from stdin).",
    )
    parser.add_argument(
        "-o",
        "--out",
        dest="out",
        default="cookies.json",
        help="Output JSON file path (default: cookies.json).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.src is not None:
        raw_text = Path(args.src).read_text(encoding="utf-8-sig")
    else:
        raw_text = _read_stdin_until_blank()

    cookies = parse_cookies(raw_text)
    entries = [
        {
            "name": name,
            "value": value,
            "domain": ".google.com",
            "path": "/",
        }
        for name, value in cookies.items()
        if value
    ]
    if not cookies:
        print("error: no cookies parsed", file=sys.stderr)
        return 1

    missing = sorted(k for k in _REQUIRED_COOKIES if not cookies.get(k))
    if missing:
        print(
            f"warning: missing required cookies: {', '.join(missing)}",
            file=sys.stderr,
        )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(entries, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {len(entries)} cookies -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
