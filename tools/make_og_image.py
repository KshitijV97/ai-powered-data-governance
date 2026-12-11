"""Render the link-preview thumbnail (site/og-image.png) from tools/og-diagram.html.

LinkedIn, Slack, X and other sites show this 1200x630 image when someone
shares the website link; site/index.html points to it with og:image.
The image is a diagram of the proof of concept, drawn as SVG in
tools/og-diagram.html. Edit that file, then rerun:

    python tools/make_og_image.py

Needs a Chromium build: set CHROME to its path, or install Playwright's
headless shell (``npx playwright install chromium-headless-shell``).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "tools" / "og-diagram.html"
OUT = ROOT / "site" / "og-image.png"


def find_chrome() -> str:
    if os.environ.get("CHROME"):
        return os.environ["CHROME"]
    cache = Path.home() / "Library" / "Caches" / "ms-playwright"
    if not cache.exists():
        cache = Path.home() / ".cache" / "ms-playwright"
    hits = sorted(
        cache.glob("chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell")
    )
    if not hits:
        sys.exit("No Chromium found: set CHROME or install Playwright's headless shell.")
    return str(hits[-1])


def main() -> None:
    subprocess.run(
        [
            find_chrome(),
            "--headless",
            "--hide-scrollbars",
            "--force-device-scale-factor=1",
            "--window-size=1200,630",
            f"--screenshot={OUT}",
            SRC.as_uri(),
        ],
        check=True,
        capture_output=True,
    )
    print(f"wrote {OUT} ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
