#!/usr/bin/env python3
"""Day 5 CLI — generate a Playwright test from a user story and a real page.

Usage:
    # Local HTML file (no browser needed):
    python scripts/generate_playwright_test.py \
        "As a user I can log in with my username and password" \
        examples/sample_login.html

    # Live/rendered page via Playwright (http(s):// or file://):
    python scripts/generate_playwright_test.py "<user story>" https://example.com
    python scripts/generate_playwright_test.py --render "<user story>" examples/sample_login.html

    # Write the test to a file instead of stdout:
    python scripts/generate_playwright_test.py "<user story>" examples/sample_login.html \
        -o tests/test_login_generated.py

Selectors are resolved by the model through locator tools grounded in the page's
accessibility tree, not invented. Reads OLLAMA_HOST / OLLAMA_MODEL from a local
.env (see .env.example). Requires a running Ollama with the configured model
(see docs/day1-setup.md).
"""

from __future__ import annotations

import sys
from pathlib import Path

from tracearchitect.domtree import accessibility_tree, to_outline
from tracearchitect.testsynth import generate_playwright_test

_USAGE = (
    "usage: python scripts/generate_playwright_test.py [--render] "
    '"<user story>" <file-or-url> [-o OUT]'
)


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv()


def _page_html(target: str, *, render: bool) -> tuple[str, str]:
    """Return ``(html, url)`` for a local file or a URL, mirroring dom_snapshot."""
    is_url = target.startswith(("http://", "https://", "file://"))
    if render or is_url:
        url = target if is_url else Path(target).resolve().as_uri()
        # Reuse the Day 4 renderer to get the post-JavaScript DOM.
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(url, timeout=15000, wait_until="load")
                html = page.content()
            finally:
                browser.close()
        return html, url
    path = Path(target)
    return path.read_text(encoding="utf-8"), path.resolve().as_uri()


def main(argv: list[str]) -> int:
    render = False
    out: str | None = None
    args = list(argv)

    if args and args[0] == "--render":
        render = True
        args = args[1:]
    for flag in ("-o", "--out"):
        if flag in args:
            index = args.index(flag)
            if index + 1 >= len(args):
                print(_USAGE, file=sys.stderr)
                return 2
            out = args[index + 1]
            del args[index : index + 2]

    if len(args) != 2 or not args[0].strip() or not args[1].strip():
        print(_USAGE, file=sys.stderr)
        return 2

    user_story, target = args
    _load_env()

    try:
        html, url = _page_html(target, render=render)
        print(
            "page outline given to the model:\n"
            + to_outline(accessibility_tree(html))
            + "\n",
            file=sys.stderr,
        )
        source = generate_playwright_test(user_story, html, url=url)
    except Exception as exc:  # noqa: BLE001 - friendly CLI error
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        print(
            "hint: is Ollama running and the model pulled? See docs/day1-setup.md",
            file=sys.stderr,
        )
        return 1

    if out:
        Path(out).write_text(source, encoding="utf-8")
        print(f"wrote {out}", file=sys.stderr)
    else:
        print(source)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
