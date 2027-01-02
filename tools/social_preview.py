"""Draws docs/social-preview.png, the picture that GitHub shows with a link to the repository.

uv run python tools/social_preview.py

It needs Playwright's Chromium, or an installed browser that LOCALMASON_TEST_BROWSER names, such as
msedge. CONTRIBUTING.md says how to upload the picture.
"""

import os
from pathlib import Path

from playwright.sync_api import sync_playwright

DOCS = Path(__file__).parent.parent / "docs"
WIDTH, HEIGHT = 1280, 640  # what GitHub asks for

PAGE = """<!doctype html>
<meta charset="utf-8">
<style>
  body {
    margin: 0;
    height: 100vh;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    background: #faf6f2;
    color: #2b211c;
    font-family: "Segoe UI", system-ui, sans-serif;
  }
  svg { width: 240px; height: 240px; }
  h1 { margin: 24px 0 0; font-size: 96px; line-height: 1.2; }
  p { margin: 0; font-size: 40px; color: #6d5a4f; }
</style>
%s
<h1>LocalMason</h1>
<p>Your own build server</p>
"""


def main():
    logo = (DOCS / "logo.svg").read_text("utf-8")
    with sync_playwright() as tool:
        channel = os.environ.get("LOCALMASON_TEST_BROWSER") or None
        browser = tool.chromium.launch(channel=channel)
        page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT})
        page.set_content(PAGE % logo)
        page.screenshot(path=DOCS / "social-preview.png")
        browser.close()


if __name__ == "__main__":
    main()
